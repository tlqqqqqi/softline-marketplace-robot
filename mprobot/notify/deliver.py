"""Idempotent delivery records in `notifications` (idempotency_key unique).

Keys: Telegram `telegram:<chat_id>:deal:<deal_id>:<event>`, e-mail `email:<recipient>:<MSK date>`.
`claim` inserts the row once (ON CONFLICT DO NOTHING) and locks it; it returns None when the message was already
sent or the attempt budget is spent. Delivery is at-least-once: a crash between the send and the commit can repeat
one message, never more per crash.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import Notification

MAX_ATTEMPTS = 5


def telegram_key(chat_id: str, deal_id: int, event: str) -> str:
    return f"telegram:{chat_id}:deal:{deal_id}:{event}"


def email_key(recipient: str, msk_date) -> str:
    return f"email:{recipient.strip().lower()}:{msk_date:%Y-%m-%d}"


async def claim(session: AsyncSession, *, channel: str, key: str, recipient: str, event: str,
                deal_id: int | None = None, payload: dict | None = None) -> Notification | None:
    await session.execute(pg_insert(Notification).values(
        channel=channel, idempotency_key=key, recipient=recipient, event=event, deal_id=deal_id,
        payload=payload or {},
    ).on_conflict_do_nothing(index_elements=[Notification.idempotency_key]))
    row = (await session.execute(
        select(Notification).where(Notification.idempotency_key == key).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one()
    if row.status == "sent" or row.attempts >= MAX_ATTEMPTS:
        return None
    return row


def mark_sent(row: Notification, **payload) -> None:
    row.status = "sent"
    row.attempts = row.attempts + 1
    row.sent_at = datetime.now(UTC)
    row.last_error = None
    row.payload = {**(row.payload or {}), **payload}


def mark_failed(row: Notification, exc: BaseException) -> None:
    row.status = "failed"
    row.attempts = row.attempts + 1
    row.last_error = f"{type(exc).__name__}: {exc}"[:2000]


def exhausted(row: Notification) -> bool:
    return row.attempts >= MAX_ATTEMPTS
