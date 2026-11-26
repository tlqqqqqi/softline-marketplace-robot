"""Delivery claims: the attempt is committed before the send; an in-flight or crashed attempt is never re-sent
past the attempt cap."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Lot, Notification
from mprobot.notify import deliver, telegram
from mprobot.notify import stage as notify_stage
from mprobot.worker import Worker

URL = "https://api.telegram.org/bot1:t/sendMessage"


async def _row(session_factory, key="k1"):
    async with session_factory() as s:
        return (await s.execute(select(Notification).where(Notification.idempotency_key == key))).scalar_one()


async def _claim(session_factory, now):
    return await deliver.claim(session_factory, channel="email", key="k1", recipient="a@x.test",
                               event="daily_digest", now=now)


async def test_claim_commits_the_attempt_and_blocks_a_second_sender_while_in_flight(session_factory):
    t0 = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)
    first = await _claim(session_factory, t0)
    assert first.outcome == deliver.GO and first.attempt == 1
    row = await _row(session_factory)  # visible from another session: it was committed
    assert (row.status, row.attempts) == ("pending", 1) and row.payload.get(deliver.IN_FLIGHT)
    assert (await _claim(session_factory, t0 + timedelta(minutes=1))).outcome == deliver.BUSY

    await deliver.finish_sent(session_factory, first, deal_ids=[1])
    row = await _row(session_factory)
    assert (row.status, row.attempts) == ("sent", 1) and deliver.IN_FLIGHT not in row.payload
    assert row.payload["deal_ids"] == [1] and row.sent_at is not None
    assert (await _claim(session_factory, t0 + timedelta(hours=1))).outcome == deliver.DONE


async def test_a_crashed_attempt_is_retried_after_the_lease_but_never_past_the_cap(session_factory):
    t = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)
    for n in range(1, deliver.MAX_ATTEMPTS + 1):
        c = await _claim(session_factory, t)
        assert (c.outcome, c.attempt) == (deliver.GO, n)
        t += deliver.LEASE + timedelta(seconds=1)  # the sender "crashed": no finish_* call
    assert (await _claim(session_factory, t)).outcome == deliver.EXHAUSTED
    row = await _row(session_factory)
    assert (row.status, row.attempts) == ("pending", deliver.MAX_ATTEMPTS) and row.payload.get(deliver.IN_FLIGHT)


async def test_failed_attempt_records_only_the_given_error(session_factory):
    c = await _claim(session_factory, datetime(2026, 11, 28, 6, 0, tzinfo=UTC))
    await deliver.finish_failed(session_factory, c, "smtp data failed: code 554")
    row = await _row(session_factory)
    assert (row.status, row.attempts, row.last_error) == ("failed", 1, "smtp data failed: code 554")
    assert deliver.IN_FLIGHT not in row.payload
    again = await _claim(session_factory, datetime(2026, 11, 28, 6, 1, tzinfo=UTC))
    assert (again.outcome, again.attempt) == (deliver.GO, 2)


def _settings():
    return Settings(_env_file=None, telegram_bot_token="1:t", telegram_chat_id="-42")


async def test_stage_commits_the_claim_before_sending(session_factory, seed, monkeypatch):
    seen = {}

    async def fake_send(settings, text, **kw):
        async with session_factory() as s:  # another connection: sees only committed data
            seen["rows"] = [(r.status, r.attempts) for r in (await s.execute(select(Notification))).scalars()]
        return 9

    monkeypatch.setattr(telegram, "send_message", fake_send)
    lot_id, _ = await seed(ext="E-1", met=5)
    worker = Worker(_settings(), session_factory, handlers={"notify": notify_stage.handle}, descriptors={})
    await worker.run_step(stages.STEP_BY_NAME["notify"])
    assert seen["rows"] == [("pending", 1)]
    async with session_factory() as s:
        assert (await s.get(Lot, lot_id)).stage == stages.NOTIFIED
    assert [(r.status, r.attempts) for r in [await _one(session_factory)]] == [("sent", 1)]


async def _one(session_factory):
    async with session_factory() as s:
        return (await s.execute(select(Notification))).scalar_one()


@respx.mock
async def test_a_crash_mid_send_is_not_resent_by_the_next_tick(session_factory, seed):
    sends = []

    def crash(request):  # the process dies mid-send (after the provider may have accepted it)
        sends.append(request)
        raise asyncio.CancelledError

    route = respx.post(URL).mock(side_effect=crash)
    lot_id, _ = await seed(ext="E-2", met=5)
    worker = Worker(_settings(), session_factory, handlers={"notify": notify_stage.handle}, descriptors={})
    with pytest.raises(asyncio.CancelledError):
        await worker.run_step(stages.STEP_BY_NAME["notify"])
    route.side_effect = None
    route.return_value = httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    await worker.run_step(stages.STEP_BY_NAME["notify"])
    assert len(sends) == 1 and route.call_count == 0  # in flight (lease not expired): the next tick does not send again
    row = await _one(session_factory)
    assert (row.status, row.attempts) == ("pending", 1)
    async with session_factory() as s:
        assert (await s.get(Lot, lot_id)).stage == stages.KP_READY
