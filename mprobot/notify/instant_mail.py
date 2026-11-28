"""Instant e-mail: one message per recipient per new qualifying deal, when `notify.instant.email` is on.

Called from the notify stage (`notify.stage.handle`) next to Telegram, under the same rules (min_fit, retro never,
deadline not passed, quiet hours / days off / urgent_always). Subject «Новая сделка {met}/5: <title>», the digest's
one-deal HTML card plus a plain-text part, the deal's КП files attached (no Excel). Idempotent per recipient + deal:
`email:<recipient>:deal:<deal_id>:qualified` in `notifications`, claimed before the send (see `deliver`).
"""

from __future__ import annotations

import html as html_lib
import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.config import Settings
from mprobot.db.models import Deal, Lot
from mprobot.notify import daily, deliver
from mprobot.notify.mail import MailError, mail_enabled, send_mail
from mprobot.notify.recipients import effective_recipients

logger = logging.getLogger("mprobot.notify.instant_mail")

EVENT = "qualified_email"
SUBJECT_TITLE = 150
NO_KP = "КП пока не готово: нужна проверка менеджером."


def key(recipient: str, deal_id: int) -> str:
    return f"email:{daily.norm(recipient)}:deal:{deal_id}:qualified"


async def recipients(session: AsyncSession, settings: Settings) -> list[str]:
    """The effective list when mail can be sent at all, else []."""
    rcpts = await effective_recipients(session, settings)
    return rcpts if mail_enabled(settings, rcpts) else []


def subject(lot: Lot, deal: Deal) -> str:
    title = " ".join(str(lot.title).split())
    if len(title) > SUBJECT_TITLE:
        title = title[: SUBJECT_TITLE - 1] + "…"
    return f"Новая сделка {deal.met}/5: {title}"


def render_text(settings: Settings, lot: Lot, deal: Deal, files) -> str:
    lines = [f"Новая сделка {deal.met}/5", "", *daily.deal_text(settings, lot, deal)]
    lines += ["", "КП во вложении." if files else NO_KP]
    return "\n".join(lines)


def render_html(settings: Settings, lot: Lot, deal: Deal, files) -> str:
    head = "КП во вложении." if files else NO_KP
    return daily.html_page(f"Новая сделка {deal.met}/5", html_lib.escape(head),
                           daily.deal_card_html(settings, lot, deal), [])


async def send(sf: async_sessionmaker, settings: Settings, recipient: str, lot: Lot, deal: Deal, files) -> str:
    """Claim, send, record. Returns stage.DONE (sent, already sent, or out of attempts) or stage.WAIT (in flight, or
    failed and retried on a later tick). `files` is an async callable returning the КП attachments."""
    from mprobot.notify.stage import DONE, WAIT

    claim = await deliver.claim(sf, channel="email", key=key(recipient, deal.id), recipient=recipient, event=EVENT,
                                deal_id=deal.id, payload={"lot_hash": lot.content_hash})
    if claim.outcome == deliver.BUSY:
        return WAIT
    if claim.outcome != deliver.GO:
        return DONE
    try:
        kp = await files()
        await send_mail(settings, [recipient], subject(lot, deal), render_text(settings, lot, deal, kp), kp,
                        html=render_html(settings, lot, deal, kp))
    except Exception as exc:  # noqa: BLE001 - recorded, retried next tick; never blocks Telegram
        error = str(exc) if isinstance(exc, MailError) else f"build failed: {type(exc).__name__}"
        await deliver.finish_failed(sf, claim, error)
        logger.warning("instant mail for deal %s to %s failed (attempt %s): %s", deal.id, recipient, claim.attempt,
                       error)
        return DONE if deliver.exhausted(claim) else WAIT
    await deliver.finish_sent(sf, claim, attachments=[a.filename for a in kp])
    return DONE
