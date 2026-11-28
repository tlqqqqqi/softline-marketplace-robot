"""Notification settings (`settings` key `notify`): threshold, channels, quiet hours, days off, urgent override."""

import json
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
import respx
from pydantic import ValidationError
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Lot, Notification, Setting
from mprobot.notify import daily, prefs
from mprobot.notify import stage as notify_stage
from mprobot.web.app import create_app
from mprobot.worker import Worker

MSK = timezone(timedelta(hours=3))
URL = "https://api.telegram.org/bot1:t/sendMessage"
OK = httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
ALL_DAYS = [0, 1, 2, 3, 4, 5, 6]


def _tg_settings(**kw):
    base = dict(_env_file=None, telegram_bot_token="1:t", telegram_chat_id="-42", public_base_url="https://stand.test")
    return Settings(**(base | kw))


async def _store(session_factory, value):
    async with session_factory() as s, s.begin():
        await s.merge(Setting(key=prefs.KEY, value=value))


async def _notify(session_factory, settings=None):
    worker = Worker(settings or _tg_settings(), session_factory, handlers={"notify": notify_stage.handle},
                    descriptors={})
    return await worker.run_step(stages.STEP_BY_NAME["notify"])


async def _stage(session_factory, lot_id):
    async with session_factory() as s:
        return (await s.get(Lot, lot_id)).stage


def msk(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=MSK)


# --- validation and defaults ---------------------------------------------------------------------------------------

def test_defaults():
    p = prefs.NotifySettings()
    assert (p.min_fit, p.telegram, p.email, p.quiet_start, p.quiet_end, p.days_off, p.urgent_always) == \
        (4, True, True, None, None, [], True)


def test_validation():
    p = prefs.NotifySettings(min_fit=3, quiet_start="22:00", quiet_end="08:30", days_off=[6, 5, 5])
    assert p.days_off == [5, 6]
    for bad in ({"min_fit": 2}, {"min_fit": 6}, {"quiet_start": "24:00"}, {"quiet_end": "8:00"},
                {"quiet_start": "12:60"}, {"days_off": [7]}, {"days_off": [-1]}, {"extra": 1}):
        with pytest.raises(ValidationError):
            prefs.NotifySettings(**bad)


async def test_notify_settings_defaults_without_row_and_on_a_corrupt_row(session_factory):
    configured = _tg_settings()
    async with session_factory() as s:
        assert await prefs.notify_settings(s, configured) == prefs.NotifySettings()
        # telegram not configured on the server: the channel is off whatever the stored toggle says
        assert (await prefs.notify_settings(s, _tg_settings(telegram_bot_token=""))).telegram is False
    await _store(session_factory, {"min_fit": "junk"})
    async with session_factory() as s:
        assert await prefs.notify_settings(s, configured) == prefs.NotifySettings()
    await _store(session_factory, {"min_fit": 5, "days_off": [0]})
    async with session_factory() as s:
        got = await prefs.notify_settings(s, configured)
    assert (got.min_fit, got.days_off, got.email) == (5, [0], True)


# --- the clock rules -----------------------------------------------------------------------------------------------

def test_quiet_window_plain_and_wrapping_midnight():
    day = prefs.NotifySettings(quiet_start="13:00", quiet_end="15:00")
    assert prefs.in_quiet(day, msk(2026, 11, 25, 13, 0))
    assert prefs.in_quiet(day, msk(2026, 11, 25, 14, 59))
    assert not prefs.in_quiet(day, msk(2026, 11, 25, 15, 0))
    assert not prefs.in_quiet(day, msk(2026, 11, 25, 12, 59))
    night = prefs.NotifySettings(quiet_start="22:00", quiet_end="08:00")
    assert prefs.in_quiet(night, msk(2026, 11, 25, 23, 30))
    assert prefs.in_quiet(night, msk(2026, 11, 26, 3, 0))
    assert prefs.in_quiet(night, msk(2026, 11, 26, 7, 59))
    assert not prefs.in_quiet(night, msk(2026, 11, 26, 8, 0))
    assert not prefs.in_quiet(night, msk(2026, 11, 25, 21, 59))
    # judged in MSK: 20:00 UTC is 23:00 MSK
    assert prefs.in_quiet(night, datetime(2026, 11, 25, 20, 0, tzinfo=UTC))
    # a half-set or empty window is no window
    assert not prefs.in_quiet(prefs.NotifySettings(quiet_start="22:00"), msk(2026, 11, 25, 23, 0))
    assert not prefs.in_quiet(prefs.NotifySettings(quiet_start="10:00", quiet_end="10:00"), msk(2026, 11, 25, 10, 0))


def test_day_off_and_urgent_override():
    weekend = prefs.NotifySettings(days_off=[5, 6])
    sat, mon = msk(2026, 11, 28, 12), msk(2026, 11, 30, 12)  # 28.11.2026 is a Saturday
    assert prefs.is_day_off(weekend, sat) and not prefs.is_day_off(weekend, mon)
    assert not prefs.may_send(weekend, sat, urgent=False)
    assert prefs.may_send(weekend, sat, urgent=True)
    assert prefs.may_send(weekend, mon, urgent=False)
    strict = prefs.NotifySettings(days_off=[5, 6], urgent_always=False)
    assert not prefs.may_send(strict, sat, urgent=True)
    assert prefs.is_urgent(sat + timedelta(hours=23), sat)
    assert not prefs.is_urgent(sat + timedelta(hours=25), sat)
    assert not prefs.is_urgent(sat - timedelta(hours=1), sat)  # passed: not urgent, simply gone
    assert not prefs.is_urgent(None, sat)


# --- Telegram ------------------------------------------------------------------------------------------------------

@respx.mock
async def test_threshold_follows_min_fit_and_title_shows_the_score(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    three, _ = await seed(ext="T-3", met=3)
    four, _ = await seed(ext="T-4", met=4)
    await _notify(session_factory)  # default min_fit 4
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content)["text"].startswith("<b>Новая сделка 4/5</b>\n")
    assert await _stage(session_factory, three) == stages.NOTIFIED  # below the threshold: passed through

    await _store(session_factory, {"min_fit": 5})
    four_b, _ = await seed(ext="T-4b", met=4)
    await _notify(session_factory)
    assert route.call_count == 1 and await _stage(session_factory, four_b) == stages.NOTIFIED


@respx.mock
async def test_day_off_defers_then_delivers_when_allowed(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    await _store(session_factory, {"days_off": ALL_DAYS})
    lot_id, deal_id = await seed(ext="Q-1", met=5)
    await _notify(session_factory)
    await _notify(session_factory)
    assert route.call_count == 0
    assert await _stage(session_factory, lot_id) == stages.KP_READY  # deferred, not dropped
    async with session_factory() as s:
        assert (await s.execute(select(Notification))).scalars().all() == []

    await _store(session_factory, {"days_off": []})
    await _notify(session_factory)
    assert route.call_count == 1 and await _stage(session_factory, lot_id) == stages.NOTIFIED


@respx.mock
async def test_quiet_window_defers(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    now = datetime.now(MSK)
    start, end = (now - timedelta(hours=1)).strftime("%H:%M"), (now + timedelta(hours=1)).strftime("%H:%M")
    await _store(session_factory, {"quiet_start": start, "quiet_end": end})
    lot_id, _ = await seed(ext="Q-2", met=5)
    await _notify(session_factory)
    assert route.call_count == 0 and await _stage(session_factory, lot_id) == stages.KP_READY


@respx.mock
async def test_urgent_deal_is_sent_on_a_day_off_unless_switched_off(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    await _store(session_factory, {"days_off": ALL_DAYS})
    urgent, _ = await seed(ext="U-1", met=5, deadline_in=timedelta(hours=12))
    await _notify(session_factory)
    assert route.call_count == 1 and await _stage(session_factory, urgent) == stages.NOTIFIED

    await _store(session_factory, {"days_off": ALL_DAYS, "urgent_always": False})
    urgent2, _ = await seed(ext="U-2", met=5, deadline_in=timedelta(hours=12))
    await _notify(session_factory)
    assert route.call_count == 1 and await _stage(session_factory, urgent2) == stages.KP_READY


@respx.mock
async def test_retro_lots_and_telegram_toggle_off_are_never_announced(session_factory, seed):
    route = respx.post(URL).mock(return_value=OK)
    retro, _ = await seed(ext="R-1", met=5, raw={"retro": True})
    await _notify(session_factory)
    assert route.call_count == 0 and await _stage(session_factory, retro) == stages.NOTIFIED

    await _store(session_factory, {"telegram": False})
    off, _ = await seed(ext="R-2", met=5)
    await _notify(session_factory)
    assert route.call_count == 0 and await _stage(session_factory, off) == stages.NOTIFIED


# --- daily e-mail --------------------------------------------------------------------------------------------------

def _mail_settings(smtp, tmp_path, **kw):
    base = dict(_env_file=None, smtp_host="127.0.0.1", smtp_port=smtp.port, smtp_password="",
                recipient="a@example.test", daily_mail_hour_msk=9, data_dir=tmp_path, fit_threshold=4,
                smtp_mode="catcher")
    return Settings(**(base | kw))


async def fake_excel(session, settings):
    return b"PK-excel"


def _body(smtp):
    return smtp.inbox[-1].message.get_body(("plain",)).get_content()


async def test_daily_uses_min_fit_not_fit_threshold(session_factory, smtp_server, tmp_path, seed):
    now = datetime.now(MSK).replace(hour=10)
    await seed(ext="M-4", met=4)
    await seed(ext="M-5", met=5)
    await _store(session_factory, {"min_fit": 5})
    s = _mail_settings(smtp_server, tmp_path, fit_threshold=3)
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == ["a@example.test"]
    body = _body(smtp_server)
    assert "M-5" in body and "M-4" not in body


async def test_daily_honours_email_off(session_factory, smtp_server, tmp_path, seed):
    await seed(ext="E-5", met=5)
    await _store(session_factory, {"email": False})
    s = _mail_settings(smtp_server, tmp_path)
    assert await daily.run_daily(session_factory, s, now=datetime.now(MSK).replace(hour=10),
                                 excel_builder=fake_excel) == []
    assert smtp_server.inbox == []


async def test_daily_skips_a_day_off_unless_an_urgent_deal_is_new(session_factory, smtp_server, tmp_path, seed):
    now = datetime.now(MSK).replace(hour=10, minute=0)
    s = _mail_settings(smtp_server, tmp_path)
    await _store(session_factory, {"days_off": [now.weekday()]})
    await seed(ext="D-calm", met=5, deadline_in=timedelta(days=5))
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == []
    assert smtp_server.inbox == []
    async with session_factory() as ses:  # skipped before the claim: nothing recorded, the next day is unaffected
        assert (await ses.execute(select(Notification))).scalars().all() == []

    await _store(session_factory, {"days_off": [now.weekday()], "urgent_always": False})
    await seed(ext="D-urgent", met=5, deadline_in=(now + timedelta(hours=20)) - datetime.now(MSK))
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == []

    await _store(session_factory, {"days_off": [now.weekday()]})
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == ["a@example.test"]
    body = _body(smtp_server)
    assert "D-urgent" in body and "D-calm" in body  # the whole digest goes out


# --- API -----------------------------------------------------------------------------------------------------------

@pytest.fixture
async def client_for(session_factory):
    clients = []

    async def _make(settings):
        app = create_app(settings=settings, session_factory=session_factory)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        clients.append(client)
        r = await client.post("/api/login", json={"login": "jury", "password": "s3cret"})
        assert r.status_code == 200, r.text
        return client

    yield _make
    for c in clients:
        await c.aclose()


def _web(**kw):
    return _tg_settings(web_login="jury", web_password="s3cret", web_session_secret="k" * 32, **kw)


async def test_api_notify_defaults_configured_flag_and_no_token(client_for):
    body = (await (await client_for(_web())).get("/api/settings")).json()
    assert body["notify"] == {"min_fit": 4, "telegram": True, "email": True, "quiet_start": None,
                              "quiet_end": None, "days_off": [], "urgent_always": True,
                              "cohort": {"mode": "daily", "every_hours": 4, "times": []},
                              "instant": {"telegram": True, "email": False},
                              "report": {"telegram": False, "email": True}}
    assert body["telegram_configured"] is True
    assert "1:t" not in str(body)
    body = (await (await client_for(_web(telegram_bot_token=""))).get("/api/settings")).json()
    assert body["telegram_configured"] is False
    assert body["notify"]["telegram"] is True  # the stored toggle is kept for when the bot gets configured


async def test_api_notify_put_merges_and_validates(client_for):
    client = await client_for(_web())
    r = await client.put("/api/settings", json={"notify": {"min_fit": 5, "quiet_start": "22:00",
                                                           "quiet_end": "08:00", "days_off": [6, 5]}})
    assert r.status_code == 200, r.text
    assert r.json()["notify"] == {"min_fit": 5, "telegram": True, "email": True, "quiet_start": "22:00",
                                  "quiet_end": "08:00", "days_off": [5, 6], "urgent_always": True,
                                  "cohort": {"mode": "daily", "every_hours": 4, "times": []},
                                  "instant": {"telegram": True, "email": False},
                                  "report": {"telegram": False, "email": True}}
    # a partial patch keeps the other fields; null clears the quiet window
    r = await client.put("/api/settings", json={"notify": {"email": False, "quiet_start": None, "quiet_end": None}})
    n = r.json()["notify"]
    assert (n["min_fit"], n["email"], n["quiet_start"], n["days_off"]) == (5, False, None, [5, 6])
    # an unrelated save leaves notify alone
    assert (await client.put("/api/settings", json={"fit_threshold": 3})).json()["notify"] == n
    for bad in ({"min_fit": 2}, {"min_fit": None}, {"quiet_start": "25:00"}, {"days_off": [9]}, {"x": 1},
                {"telegram": None}):
        assert (await client.put("/api/settings", json={"notify": bad})).status_code == 422, bad
    assert (await client.put("/api/settings", json={"telegram_configured": True})).status_code == 422


async def test_api_notify_put_replaces_instant_and_report_whole_and_keeps_the_rest(client_for):
    client = await client_for(_web())
    r = await client.put("/api/settings", json={"notify": {"min_fit": 5, "report": {"telegram": True, "email": True}}})
    assert r.status_code == 200, r.text
    r = await client.put("/api/settings", json={"notify": {"instant": {"telegram": False, "email": True}}})
    n = r.json()["notify"]
    assert (n["min_fit"], n["instant"], n["report"]) == (5, {"telegram": False, "email": True},
                                                         {"telegram": True, "email": True})
    for bad in ({"instant": {"sms": True}}, {"report": {"email": "yes"}}, {"instant": None}):
        assert (await client.put("/api/settings", json={"notify": bad})).status_code == 422, bad
