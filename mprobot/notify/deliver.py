"""Idempotent delivery records in `notifications` (idempotency_key unique).

Keys: Telegram `telegram:<chat_id>:deal:<deal_id>:<event>`, e-mail `email:<recipient>:<MSK date>`.

Three short transactions per attempt, each on its own session from the given factory:
1. `claim` inserts the row once (ON CONFLICT DO NOTHING), locks it, counts the attempt and marks it in flight
   (`payload.sending_since`), and COMMITS before anything is sent;
2. the caller sends;
3. `finish_sent` / `finish_failed` record the outcome and clear the in-flight mark.
The status column only allows pending/sent/failed, so "sending" is status `pending` + `payload.sending_since`.
A row in flight for less than LEASE is BUSY (another worker is sending, or a crash just happened); after LEASE the
crashed attempt is presumed lost and a new attempt may start, but the attempt counter is never reset, so one message
is sent at most MAX_ATTEMPTS times in total, crashes included.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.db.models import Notification

MAX_ATTEMPTS = 5
LEASE = timedelta(minutes=15)
IN_FLIGHT = "sending_since"

GO = "go"  # this caller owns the attempt and must send, then finish_*
DONE = "done"  # already sent
BUSY = "busy"  # an attempt is in flight (or crashed less than LEASE ago)
EXHAUSTED = "exhausted"  # MAX_ATTEMPTS spent


@dataclass(frozen=True)
class Claim:
    outcome: str
    row_id: int
    attempt: int
    payload: dict


def telegram_key(chat_id: str, deal_id: int, event: str) -> str:
    return f"telegram:{chat_id}:deal:{deal_id}:{event}"


def email_key(recipient: str, msk_date) -> str:
    return f"email:{recipient.strip().lower()}:{msk_date:%Y-%m-%d}"


def factory_for(session: AsyncSession) -> async_sessionmaker:
    """A session factory on the same engine as `session`, for transactions independent of the caller's."""
    return async_sessionmaker(session.bind, expire_on_commit=False)


async def claim(sf: async_sessionmaker, *, channel: str, key: str, recipient: str, event: str,
                deal_id: int | None = None, payload: dict | None = None, now: datetime | None = None) -> Claim:
    now = now or datetime.now(UTC)
    async with sf() as session, session.begin():
        await session.execute(pg_insert(Notification).values(
            channel=channel, idempotency_key=key, recipient=recipient, event=event, deal_id=deal_id,
            payload=payload or {},
        ).on_conflict_do_nothing(index_elements=[Notification.idempotency_key]))
        row = (await session.execute(
            select(Notification).where(Notification.idempotency_key == key).with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one()
        current = dict(row.payload or {})
        if row.status == "sent":
            return Claim(DONE, row.id, row.attempts, current)
        since = current.get(IN_FLIGHT)
        if since and now - datetime.fromisoformat(since) < LEASE:
            return Claim(BUSY, row.id, row.attempts, current)
        if row.attempts >= MAX_ATTEMPTS:
            return Claim(EXHAUSTED, row.id, row.attempts, current)
        row.attempts = row.attempts + 1
        row.status = "pending"
        row.payload = {**current, IN_FLIGHT: now.isoformat()}
        return Claim(GO, row.id, row.attempts, dict(row.payload))


async def finish_sent(sf: async_sessionmaker, c: Claim, **payload) -> None:
    async with sf() as session, session.begin():
        row = await session.get(Notification, c.row_id, with_for_update=True, populate_existing=True)
        row.status = "sent"
        row.sent_at = datetime.now(UTC)
        row.last_error = None
        merged = {**(row.payload or {}), **payload}
        merged.pop(IN_FLIGHT, None)
        row.payload = merged


async def note(sf: async_sessionmaker, c: Claim, **payload) -> None:
    """Record progress of an attempt in flight (part of a message already delivered) without changing its status:
    a retry reads it from `Claim.payload` and skips what already went out. Committed at once."""
    async with sf() as session, session.begin():
        row = await session.get(Notification, c.row_id, with_for_update=True, populate_existing=True)
        row.payload = {**(row.payload or {}), **payload}


async def finish_failed(sf: async_sessionmaker, c: Claim, error: str) -> None:
    """`error` must already be sanitised (operation + code, never server-provided text or a token)."""
    async with sf() as session, session.begin():
        row = await session.get(Notification, c.row_id, with_for_update=True, populate_existing=True)
        row.status = "failed"
        row.last_error = error[:2000]
        merged = dict(row.payload or {})
        merged.pop(IN_FLIGHT, None)
        row.payload = merged


def exhausted(c: Claim) -> bool:
    return c.attempt >= MAX_ATTEMPTS
