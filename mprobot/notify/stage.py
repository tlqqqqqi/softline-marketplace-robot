"""Stage `notify` (kp_ready -> notified): an instant message on a new deal with met >= notify.min_fit (see `prefs`):
Telegram and/or e-mail per `notify.instant` (e-mail: `notify.instant_mail`, one per recipient, same rules).

Registered as `mprobot.notify.stage:handle`. A deal below min_fit, a dismissed deal, a retro lot (`raw.retro`), a
passed КП deadline or every instant channel off (server config or the web toggles) pass straight to `notified`. In quiet
hours or on a day off the lot is deferred: it stays in `kp_ready` with no notification row, and every worker tick
re-checks it, so it goes out at the first allowed moment (or at once when it turns urgent and urgent_always is on).
The delivery claim commits in its own transaction before the send (see `deliver`). A failed send is recorded on the
notification row and the lot stays in `kp_ready`, so the next worker tick retries; after MAX_ATTEMPTS the lot
moves on and the row stays `failed`. While an attempt is in flight (or crashed less than `deliver.LEASE` ago) the
lot waits.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Deal, Lot
from mprobot.notify import deliver, prefs, telegram
from mprobot.notify.mail import Attachment

logger = logging.getLogger("mprobot.notify")

EVENT_QUALIFIED = "qualified_5of5"  # historical name, kept: it is part of the idempotency key
MAX_ATTEMPTS = deliver.MAX_ATTEMPTS
MSK = timezone(timedelta(hours=3))


def money(value: Decimal | None) -> str:
    if value is None:
        return "не раскрыто"
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def safe_url(url: str | None) -> str | None:
    """`url` when its scheme is http or https, else None (a link is then left out)."""
    if not url:
        return None
    try:
        scheme = urlsplit(url.strip()).scheme.lower()
    except ValueError:
        return None
    return url.strip() if scheme in ("http", "https") else None


def deal_url(settings: Settings, deal_id: int) -> str | None:
    base = settings.public_base_url.rstrip("/")
    return safe_url(f"{base}/deals/{deal_id}") if base else None


def short(text: str, limit: int) -> str:
    """Truncate plain text (before escaping, so no tag or entity is ever cut)."""
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def platform_label(lot: Lot) -> tuple[str, str]:
    """(platform name, lot number) as a manager knows them: the feed title and the platform's own number."""
    raw = lot.raw or {}
    name = raw.get("feed_title") or lot.platform
    number = raw.get("number") or lot.external_id
    return str(name), str(number)


def deal_facts(lot: Lot, deal: Deal) -> list[tuple[str, str, bool]]:
    """(label, plain value, bold) rows shared by the Telegram message and the e-mail."""
    deadline = lot.kp_deadline.astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК") if lot.kp_deadline else "не раскрыт"
    rows = [("Заказчик", lot.customer_name or "не раскрыт", False), ("НМЦ", money(lot.nmc), True),
            ("Маржа (оценка)", money(deal.margin), False), ("Срок подачи КП", deadline, False)]
    if deal.reason:
        rows.append(("Почему", deal.reason, False))
    return rows


def deal_links(lot: Lot, deal: Deal, settings: Settings) -> list[tuple[str, str]]:
    links = []
    url = deal_url(settings, deal.id)
    if url:
        links.append(("Открыть сделку", url))
    source = safe_url(lot.url)
    if source:
        links.append(("Источник", source))
    return links


TITLE_LIMIT = 300
VALUE_LIMIT = 1000


def render(lot: Lot, deal: Deal, settings: Settings) -> str:
    """Telegram HTML: every value from the lot is truncated, then escaped, and the text is built to fit the message
    limit (never cut afterwards): the reason goes first, then the links, when it would not fit."""
    e = html.escape
    name, number = platform_label(lot)
    head = [f"<b>Новая сделка {deal.met}/5</b>", "", f"<b>{e(short(lot.title, TITLE_LIMIT))}</b>",
            f"{e(short(name, 100))}, № {e(short(number, 100))}", ""]
    facts, reason = [], []
    for k, v, bold in deal_facts(lot, deal):
        v = e(short(v, VALUE_LIMIT))
        (reason if k == "Почему" else facts).append(f"{k}: <b>{v}</b>" if bold else f"{k}: {v}")
    links = [f'<a href="{e(u, quote=True)}">{t}</a>' for t, u in deal_links(lot, deal, settings)]
    tail = ["", " · ".join(links)] if links else []
    text = ""
    for lines in ([*head, *facts, *reason, *tail], [*head, *facts, *tail], [*head, *facts]):
        text = "\n".join(lines)
        if len(text) <= telegram.MAX_TEXT:
            break
    return text


async def kp_files(session: AsyncSession, settings: Settings, lot: Lot, deal: Deal) -> list:
    """The deal's newest КП files (PDF first) named for a person: КП_<площадка>_<номер>.<ext>."""
    from mprobot.notify.daily import kp_attachments  # daily imports this module

    files, _ = await kp_attachments(session, settings, [(lot, deal)])
    name, number = platform_label(lot)
    stem = re.sub(r"[^\w.-]+", "_", f"КП_{name}_{number}")[:80]
    out = [Attachment(f"{stem}.{f.filename.rsplit('.', 1)[-1]}", f.content, f.mime) for f in files]
    return sorted(out, key=lambda a: not a.filename.endswith(".pdf"))


def should_announce(lot: Lot, deal: Deal | None, now: datetime, min_fit: int = 5) -> bool:
    if deal is None or deal.met is None or deal.met < min_fit or deal.status == "dismissed":
        return False
    if (lot.raw or {}).get("retro") is True:
        return False
    return lot.kp_deadline is None or lot.kp_deadline > now


DONE, WAIT = "done", "wait"  # a channel's outcome for this lot: settled for good, or retry on a later tick


async def _telegram(sf, settings: Settings, lot: Lot, deal: Deal, files) -> str:
    claim = await deliver.claim(
        sf, channel="telegram", key=deliver.telegram_key(settings.telegram_chat_id, deal.id, EVENT_QUALIFIED),
        recipient=settings.telegram_chat_id, event=EVENT_QUALIFIED, deal_id=deal.id,
        payload={"lot_hash": lot.content_hash},
    )
    if claim.outcome == deliver.BUSY:  # another attempt is in flight (or crashed moments ago): wait a tick
        return WAIT
    if claim.outcome != deliver.GO:  # already sent, or given up earlier
        return DONE
    async def text_sent(mid: int) -> None:  # a long text went out on its own: a retry sends only the files
        await deliver.note(sf, claim, text_message_id=mid)

    try:
        message_id = await telegram.send_with_files(settings, render(lot, deal, settings), await files(),
                                                    text_sent=claim.payload.get("text_message_id"), on_text=text_sent)
    except Exception as exc:  # noqa: BLE001 - recorded, retried next tick; never blocks the e-mail
        error = str(exc) if isinstance(exc, telegram.TelegramError) else f"build failed: {type(exc).__name__}"
        await deliver.finish_failed(sf, claim, error)
        logger.warning("telegram for deal %s failed (attempt %s): %s", deal.id, claim.attempt, error)
        return DONE if deliver.exhausted(claim) else WAIT
    await deliver.finish_sent(sf, claim, message_id=message_id)
    return DONE


async def handle(session: AsyncSession, lot: Lot, settings: Settings) -> None:
    """Instant channels (notify.instant, under the telegram / email master switches): Telegram to TELEGRAM_CHAT_ID
    and/or one e-mail per recipient. Each channel is claimed and retried on its own, so a failure in one never blocks
    the other; the lot moves to `notified` only when every enabled channel is sent or out of attempts."""
    from mprobot.notify import instant_mail  # imports daily, which imports this module

    deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
    now = datetime.now(UTC)
    settings = await prefs.with_chat(session, settings)  # the chat id edited in Settings wins over env
    p = await prefs.notify_settings(session, settings)  # Telegram is off when the bot is not configured
    tg = prefs.instant_telegram(p)
    rcpts = await instant_mail.recipients(session, settings) if prefs.instant_email(p) else []
    if not (tg or rcpts) or not should_announce(lot, deal, now, p.min_fit):
        lot.stage = stages.NOTIFIED
        return
    if not prefs.may_send(p, now, urgent=prefs.is_urgent(lot.kp_deadline, now)):
        return  # quiet time / day off: stays in kp_ready, re-checked next tick
    sf = deliver.factory_for(session)
    cache: list = []

    async def files() -> list:  # read once, only when a channel actually sends
        if not cache:
            cache.append(await kp_files(session, settings, lot, deal))
        return cache[0]

    outcomes = []
    if tg:
        outcomes.append(await _telegram(sf, settings, lot, deal, files))
    for rcpt in rcpts:
        outcomes.append(await instant_mail.send(sf, settings, rcpt, lot, deal, files))
    if all(o == DONE for o in outcomes):
        lot.stage = stages.NOTIFIED
