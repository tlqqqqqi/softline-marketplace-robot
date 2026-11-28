"""Instant sweep: qualifying deals in `review` (or past `notify`) that never had an instant message get one, once."""

from datetime import UTC, datetime, timedelta

import httpx
import respx
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Deal, Notification
from mprobot.notify import deliver, prefs
from mprobot.notify import stage as notify_stage

URL = "https://api.telegram.org/bot1:t/sendMessage"
TG_EVENT = notify_stage.EVENT_QUALIFIED
OK = httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})


def _settings(**kw):
    base = dict(_env_file=None, telegram_bot_token="1:t", telegram_chat_id="-42", public_base_url="https://stand.test")
    return Settings(**(base | kw))


async def _rows(session_factory):
    async with session_factory() as s:
        return (await s.execute(select(Notification))).scalars().all()


@respx.mock
async def test_review_deal_is_announced_once_with_no_kp_note(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    _, deal_id = await seed(ext="R-1", met=4, stage=stages.REVIEW)
    settings = _settings()
    assert await notify_stage.sweep(session_factory, settings) == [deal_id]
    assert route.call_count == 1
    text = route.calls.last.request.content.decode()
    assert "R-1" in text and "проверка менеджером" in text
    [row] = await _rows(session_factory)
    key = deliver.telegram_key("-42", deal_id, notify_stage.EVENT_QUALIFIED)
    assert (row.status, row.deal_id, row.event, row.idempotency_key) == \
        ("sent", deal_id, notify_stage.EVENT_QUALIFIED, key)
    assert await notify_stage.sweep(session_factory, settings) == []
    assert route.call_count == 1


@respx.mock
async def test_sweep_skips_announced_low_retro_dismissed_expired_and_kp_ready(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    _, announced = await seed(ext="S-1", met=5, stage=stages.NOTIFIED)
    async with session_factory() as s, s.begin():
        s.add(Notification(channel="telegram", idempotency_key=deliver.telegram_key("-42", announced, TG_EVENT),
                           recipient="-42", event=TG_EVENT, deal_id=announced, status="sent", attempts=1, payload={}))
    await seed(ext="S-2", met=3, stage=stages.REVIEW)
    await seed(ext="S-3", met=5, stage=stages.REVIEW, raw={"retro": True})
    await seed(ext="S-4", met=5, stage=stages.REVIEW, deadline_in=timedelta(hours=-1))
    await seed(ext="S-5", met=5, stage=stages.KP_READY)  # the notify step owns it
    _, dismissed = await seed(ext="S-6", met=5, stage=stages.REVIEW)
    async with session_factory() as s, s.begin():
        (await s.get(Deal, dismissed)).status = "dismissed"
    _, late = await seed(ext="S-7", met=5, stage=stages.NOTIFIED)  # passed notify before it qualified
    assert await notify_stage.sweep(session_factory, _settings()) == [late]
    assert route.call_count == 1


@respx.mock
async def test_sweep_respects_days_off_and_the_cap(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    settings = _settings()
    ids = [(await seed(ext=f"Q-{i}", met=5, stage=stages.REVIEW, deadline_in=timedelta(days=5)))[1] for i in range(3)]
    async with session_factory() as s, s.begin():
        await prefs.merge(s, prefs.NotifySettings(days_off=list(range(7))))
    assert await notify_stage.sweep(session_factory, settings) == []
    assert route.call_count == 0
    async with session_factory() as s, s.begin():
        await prefs.merge(s, prefs.NotifySettings(days_off=[]))
    now = datetime.now(UTC)
    assert await notify_stage.sweep(session_factory, settings, now=now, limit=2) == ids[:2]
    assert await notify_stage.sweep(session_factory, settings, now=now, limit=2) == ids[2:]
    assert route.call_count == 3


@respx.mock
async def test_sweep_does_nothing_when_instant_channels_are_off(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    await seed(ext="O-1", met=5, stage=stages.REVIEW)
    assert await notify_stage.sweep(session_factory, _settings(telegram_bot_token="")) == []
    assert route.call_count == 0


@respx.mock
async def test_old_retro_lots_never_starve_a_newer_deal(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    for i in range(12):
        await seed(ext=f"R-{i}", met=5, stage=stages.REVIEW, raw={"retro": True})
    _, fresh = await seed(ext="R-new", met=5, stage=stages.REVIEW)
    assert await notify_stage.sweep(session_factory, _settings(), limit=2) == [fresh]
    assert route.call_count == 1


@respx.mock
async def test_a_sent_telegram_row_does_not_hide_a_pending_other_channel(session_factory, seed):
    """The settled check is per target key: another chat (or a recipient) still pending keeps the deal in the sweep."""
    route = respx.post(URL).mock(return_value=OK)
    _, deal = await seed(ext="P-1", met=5, stage=stages.REVIEW)
    async with session_factory() as s, s.begin():
        s.add(Notification(channel="telegram", idempotency_key=deliver.telegram_key("-1", deal, TG_EVENT),
                           recipient="-1", event=TG_EVENT, deal_id=deal, status="sent", attempts=1, payload={}))
    assert await notify_stage.sweep(session_factory, _settings()) == [deal]  # chat -42 never got it
    assert await notify_stage.sweep(session_factory, _settings()) == []
    assert route.call_count == 1
