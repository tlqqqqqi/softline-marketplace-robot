"""Stage `notify`: Telegram on a new deal at or above notify.min_fit, idempotent per deal + event."""

from datetime import timedelta

import httpx
import respx
from sqlalchemy import select, update

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Lot, Notification
from mprobot.notify import stage as notify_stage
from mprobot.worker import Worker

URL = "https://api.telegram.org/bot1:t/sendMessage"
OK = httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})


def _settings(**kw):
    base = dict(_env_file=None, telegram_bot_token="1:t", telegram_chat_id="-42", public_base_url="https://stand.test")
    return Settings(**(base | kw))


def _worker(session_factory, settings):
    return Worker(settings, session_factory, handlers={"notify": notify_stage.handle}, descriptors={})


async def _lot(session_factory, lot_id):
    async with session_factory() as s:
        return await s.get(Lot, lot_id)


async def _rows(session_factory):
    async with session_factory() as s:
        return (await s.execute(select(Notification))).scalars().all()


@respx.mock
async def test_new_5of5_deal_sends_once_and_rerun_is_a_noop(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    lot_id, deal_id = await seed(ext="A-1", met=5)
    worker = _worker(session_factory, _settings())
    assert await worker.run_step(stages.STEP_BY_NAME["notify"]) == 1
    assert route.call_count == 1
    text = route.calls.last.request.content.decode()
    assert "A-1" in text and f"https://stand.test/deals/{deal_id}" in text
    assert (await _lot(session_factory, lot_id)).stage == stages.NOTIFIED
    [row] = await _rows(session_factory)
    assert (row.channel, row.status, row.attempts, row.deal_id, row.recipient, row.event) == \
        ("telegram", "sent", 1, deal_id, "-42", notify_stage.EVENT_QUALIFIED)
    assert row.sent_at is not None and row.payload["message_id"] == 7

    # the lot comes back to kp_ready (e.g. a КП re-render): the same qualification event is not re-sent
    async with session_factory() as s, s.begin():
        await s.execute(update(Lot).where(Lot.id == lot_id).values(stage=stages.KP_READY))
    await worker.run_step(stages.STEP_BY_NAME["notify"])
    assert route.call_count == 1
    assert (await _lot(session_factory, lot_id)).stage == stages.NOTIFIED
    assert len(await _rows(session_factory)) == 1


@respx.mock
async def test_below_min_fit_and_disabled_telegram_pass_through_without_messages(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    three, _ = await seed(ext="B-3", met=3)
    await _worker(session_factory, _settings()).run_step(stages.STEP_BY_NAME["notify"])
    five, _ = await seed(ext="B-5", met=5)
    await _worker(session_factory, _settings(telegram_bot_token="")).run_step(stages.STEP_BY_NAME["notify"])
    assert route.call_count == 0 and await _rows(session_factory) == []
    assert (await _lot(session_factory, three)).stage == stages.NOTIFIED
    assert (await _lot(session_factory, five)).stage == stages.NOTIFIED


@respx.mock
async def test_expired_deadline_is_not_announced(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    lot_id, _ = await seed(ext="C-1", met=5, deadline_in=timedelta(hours=-1))
    await _worker(session_factory, _settings()).run_step(stages.STEP_BY_NAME["notify"])
    assert route.call_count == 0
    assert (await _lot(session_factory, lot_id)).stage == stages.NOTIFIED


@respx.mock
async def test_failure_is_persisted_and_retried_then_given_up(session_factory, seed):
    route = respx.post(URL).mock(side_effect=[httpx.Response(502, json={"ok": False, "description": "bad gw"}), OK])
    lot_id, _ = await seed(ext="D-1", met=5)
    worker = _worker(session_factory, _settings())
    await worker.run_step(stages.STEP_BY_NAME["notify"])
    [row] = await _rows(session_factory)
    assert (row.status, row.attempts) == ("failed", 1) and row.last_error == "HTTP 502"
    assert (await _lot(session_factory, lot_id)).stage == stages.KP_READY  # waits for the next tick
    await worker.run_step(stages.STEP_BY_NAME["notify"])
    [row] = await _rows(session_factory)
    assert (row.status, row.attempts) == ("sent", 2) and route.call_count == 2
    assert (await _lot(session_factory, lot_id)).stage == stages.NOTIFIED

    respx.post(URL).mock(return_value=httpx.Response(500, json={"ok": False, "description": "down"}))
    lot2, _ = await seed(ext="D-2", met=5)
    for _ in range(notify_stage.MAX_ATTEMPTS):
        await worker.run_step(stages.STEP_BY_NAME["notify"])
    row2 = [r for r in await _rows(session_factory) if r.status == "failed"][0]
    assert row2.attempts == notify_stage.MAX_ATTEMPTS
    assert (await _lot(session_factory, lot2)).stage == stages.NOTIFIED  # gave up, the pipeline moves on
