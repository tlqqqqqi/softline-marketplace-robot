"""Stage `notify` (kp_ready -> notified): Telegram on a new deal with met >= notify.min_fit (see `prefs`).

Registered as `mprobot.notify.stage:handle`. A deal below min_fit, a dismissed deal, a retro lot (`raw.retro`), a
passed КП deadline or Telegram switched off (server config or the web toggle) pass straight to `notified`. In quiet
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


def deal_url(settings: Settings, deal_id: int) -> str | None:
    base = settings.public_base_url.rstrip("/")
    return f"{base}/deals/{deal_id}" if base else None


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
    if lot.url:
        links.append(("Источник", lot.url))
    return links


def render(lot: Lot, deal: Deal, settings: Settings) -> str:
    """Telegram HTML: every value from the lot is escaped."""
    e = html.escape
    name, number = platform_label(lot)
    lines = [f"<b>Новая сделка {deal.met}/5</b>", "", f"<b>{e(lot.title)}</b>", f"{e(name)}, № {e(number)}", ""]
    lines += [f"{k}: <b>{e(v)}</b>" if bold else f"{k}: {e(v)}" for k, v, bold in deal_facts(lot, deal)]
    links = [f'<a href="{e(u, quote=True)}">{t}</a>' for t, u in deal_links(lot, deal, settings)]
    if links:
        lines += ["", " · ".join(links)]
    return "\n".join(lines)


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


async def handle(session: AsyncSession, lot: Lot, settings: Settings) -> None:
    deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
    now = datetime.now(UTC)
    if not telegram.enabled(settings):
        lot.stage = stages.NOTIFIED
        return
    p = await prefs.notify_settings(session, settings)
    if not p.telegram or not should_announce(lot, deal, now, p.min_fit):
        lot.stage = stages.NOTIFIED
        return
    if not prefs.may_send(p, now, urgent=prefs.is_urgent(lot.kp_deadline, now)):
        return  # quiet time / day off: stays in kp_ready, re-checked next tick
    sf = deliver.factory_for(session)
    claim = await deliver.claim(
        sf, channel="telegram", key=deliver.telegram_key(settings.telegram_chat_id, deal.id, EVENT_QUALIFIED),
        recipient=settings.telegram_chat_id, event=EVENT_QUALIFIED, deal_id=deal.id,
        payload={"lot_hash": lot.content_hash},
    )
    if claim.outcome == deliver.BUSY:  # another attempt is in flight (or crashed moments ago): wait a tick
        return
    if claim.outcome != deliver.GO:  # already sent, or given up earlier
        lot.stage = stages.NOTIFIED
        return
    try:
        files = await kp_files(session, settings, lot, deal)
        message_id = await telegram.send_with_files(settings, render(lot, deal, settings), files)
    except telegram.TelegramError as exc:
        await deliver.finish_failed(sf, claim, str(exc))
        logger.warning("telegram for deal %s failed (attempt %s): %s", deal.id, claim.attempt, exc)
        if deliver.exhausted(claim):
            lot.stage = stages.NOTIFIED
        return
    await deliver.finish_sent(sf, claim, message_id=message_id)
    lot.stage = stages.NOTIFIED
