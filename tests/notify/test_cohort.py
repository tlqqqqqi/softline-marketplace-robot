"""Cohort e-mail (notify.cohort: every N hours / at listed MSK times) and retro lots kept out of every e-mail."""

import io
from datetime import datetime, timedelta, timezone

import pytest
from openpyxl import load_workbook
from pydantic import ValidationError
from sqlalchemy import select, update

from mprobot.config import Settings
from mprobot.db.models import Lot, Notification, Setting
from mprobot.notify import cohort, daily, prefs

MSK = timezone(timedelta(hours=3))


def _settings(smtp, tmp_path, **kw):
    base = dict(_env_file=None, smtp_host="127.0.0.1", smtp_port=smtp.port, smtp_password="",
                recipient="a@example.test", daily_mail_hour_msk=9, data_dir=tmp_path, fit_threshold=4,
                smtp_mode="catcher", public_base_url="https://stand.test")
    return Settings(**(base | kw))


async def fake_excel(session, settings):
    return b"PK-excel"


async def _store(session_factory, value):
    async with session_factory() as s, s.begin():
        await s.merge(Setting(key=prefs.KEY, value=value))


def _today(h, mi=0, days=0):
    return (datetime.now(MSK) + timedelta(days=days)).replace(hour=h, minute=mi, second=0, microsecond=0)


def _body(received) -> str:
    return received.message.get_body(("plain",)).get_content()


async def _run(sf, s, now, builder=fake_excel):
    return await cohort.run_mail(sf, s, now=now, excel_builder=builder)


# --- settings ------------------------------------------------------------------------------------------------------

def test_cohort_defaults_and_validation():
    c = prefs.NotifySettings().cohort
    assert (c.mode, c.every_hours, c.times) == ("daily", 4, [])
    c = prefs.NotifySettings(cohort={"mode": "times", "times": ["15:30", "09:00", "09:00"]}).cohort
    assert c.times == ["09:00", "15:30"]
    for bad in ({"mode": "hourly"}, {"mode": "every", "every_hours": 0}, {"every_hours": 25},
                {"mode": "times", "times": []}, {"mode": "times", "times": ["9:00"]},
                {"times": ["24:00"]}, {"times": [f"0{i}:00" for i in range(7)]}, {"x": 1}):
        with pytest.raises(ValidationError):
            prefs.NotifySettings(cohort=bad)


# --- every N hours -------------------------------------------------------------------------------------------------

async def test_every_n_hours_sends_only_new_deals_once_per_window(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await _store(session_factory, {"cohort": {"mode": "every", "every_hours": 4}})
    await seed(ext="C-1", met=5, kp_files={"pdf": b"%PDF-c1"})
    assert await _run(session_factory, s, _today(8, 10)) == ["a@example.test"]
    msg = smtp_server.inbox[-1].message
    assert "C-1" in _body(smtp_server.inbox[-1])
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert any(n.endswith(".xlsx") for n in names) and any(n.startswith("KP-") for n in names)

    await seed(ext="C-2", met=5)
    assert await _run(session_factory, s, _today(9, 0)) == []  # same 08:00-12:00 window
    assert await _run(session_factory, s, _today(11, 59)) == []
    assert len(smtp_server.inbox) == 1
    assert await _run(session_factory, s, _today(12, 1)) == ["a@example.test"]
    body = _body(smtp_server.inbox[-1])
    assert "C-2" in body and "C-1" not in body
    assert await _run(session_factory, s, _today(12, 30)) == []
    # an empty cohort sends nothing, and the window is still recorded
    assert await _run(session_factory, s, _today(16, 5)) == []
    assert len(smtp_server.inbox) == 2
    async with session_factory() as ses:
        state = await ses.scalar(select(Setting.value).where(Setting.key == cohort.STATE_KEY))
    assert state["window"] == f"every4:{_today(16):%Y-%m-%dT%H:%M}"


async def test_daily_mode_keeps_the_nine_oclock_digest(session_factory, smtp_server, tmp_path):
    s = _settings(smtp_server, tmp_path)
    assert await _run(session_factory, s, _today(8, 59)) == []
    assert await _run(session_factory, s, _today(9, 1)) == ["a@example.test"]  # the digest goes out even empty
    assert await _run(session_factory, s, _today(12, 1)) == []
    async with session_factory() as ses:
        assert await ses.scalar(select(Setting.value).where(Setting.key == cohort.STATE_KEY)) is None


async def test_deals_sent_by_the_digest_are_not_repeated_by_a_cohort(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await seed(ext="D-1", met=5)
    assert await _run(session_factory, s, _today(9, 1)) == ["a@example.test"]
    await _store(session_factory, {"cohort": {"mode": "every", "every_hours": 2}})
    assert await _run(session_factory, s, _today(10, 1)) == []  # D-1 already mailed, nothing new
    assert len(smtp_server.inbox) == 1


# --- at listed times -----------------------------------------------------------------------------------------------

async def test_times_mode_sends_at_each_listed_msk_time(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await _store(session_factory, {"cohort": {"mode": "times", "times": ["10:00", "15:30"]}})
    await seed(ext="T-1", met=5)
    assert await _run(session_factory, s, _today(9, 59)) == []
    assert await _run(session_factory, s, _today(10, 0)) == ["a@example.test"]
    await seed(ext="T-2", met=5)
    assert await _run(session_factory, s, _today(15, 29)) == []
    assert await _run(session_factory, s, _today(15, 30)) == ["a@example.test"]
    assert await _run(session_factory, s, _today(23, 0)) == []
    bodies = [_body(r) for r in smtp_server.inbox]
    assert len(bodies) == 2 and "T-1" in bodies[0] and "T-2" in bodies[1] and "T-1" not in bodies[1]
    async with session_factory() as ses:
        rows = (await ses.execute(select(Notification).order_by(Notification.id))).scalars().all()
    assert [(r.event, r.status) for r in rows] == [(cohort.EVENT_COHORT, "sent")] * 2


# --- toggles, quiet hours, days off --------------------------------------------------------------------------------

async def test_cohort_honours_email_off(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await _store(session_factory, {"email": False, "cohort": {"mode": "every", "every_hours": 1}})
    await seed(ext="E-1", met=5)
    assert await _run(session_factory, s, _today(10, 5)) == []
    assert smtp_server.inbox == []


async def test_quiet_hours_defer_the_cohort_to_the_first_allowed_tick(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await _store(session_factory, {"quiet_start": "22:00", "quiet_end": "08:30", "days_off": [],
                                   "cohort": {"mode": "times", "times": ["08:00"]}})
    await seed(ext="Q-1", met=5)
    assert await _run(session_factory, s, _today(8, 0)) == []
    assert smtp_server.inbox == []
    assert await _run(session_factory, s, _today(8, 31)) == ["a@example.test"]
    assert "Q-1" in _body(smtp_server.inbox[-1])


async def test_day_off_skips_unless_an_urgent_deal_is_new(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    now = _today(10, 5)
    await _store(session_factory, {"days_off": [now.weekday()], "cohort": {"mode": "every", "every_hours": 1}})
    await seed(ext="O-calm", met=5, deadline_in=timedelta(days=5))
    assert await _run(session_factory, s, now) == []
    await seed(ext="O-urgent", met=5, deadline_in=(now + timedelta(hours=20)) - datetime.now(MSK))
    assert await _run(session_factory, s, now + timedelta(minutes=1)) == ["a@example.test"]
    body = _body(smtp_server.inbox[-1])
    assert "O-urgent" in body and "O-calm" in body


# --- retro lots never reach an e-mail ------------------------------------------------------------------------------

async def _seed_retro(session_factory, seed, tmp_path):
    """A live deal plus two retro deals (future deadline, no deadline), all 5/5 with КП files."""
    await seed(ext="LIVE-1", met=5, kp_files={"pdf": b"%PDF-live"})
    await seed(ext="RETRO-F", met=5, raw={"retro": True}, kp_files={"pdf": b"%PDF-retro-f"})
    lot_id, _ = await seed(ext="RETRO-N", met=5, raw={"retro": True}, kp_files={"pdf": b"%PDF-retro-n"})
    async with session_factory() as ses, ses.begin():
        await ses.execute(update(Lot).where(Lot.id == lot_id).values(kp_deadline=None))


def _assert_no_retro(received):
    msg = received.message
    assert "LIVE-1" in _body(received)
    assert "RETRO" not in _body(received) and b"RETRO" not in received.data
    kp = {p.get_filename(): p.get_content() for p in msg.iter_attachments() if p.get_filename().startswith("KP-")}
    assert list(kp.values()) == [b"%PDF-live"]
    xlsx = next(p.get_content() for p in msg.iter_attachments() if p.get_filename().endswith(".xlsx"))
    cells = [str(c.value) for ws in load_workbook(io.BytesIO(xlsx)).worksheets for row in ws.iter_rows() for c in row]
    assert any("LIVE-1" in c for c in cells) and not any("RETRO" in c for c in cells)


@pytest.mark.parametrize("builder", ["export", "fallback"])
async def test_retro_lots_never_reach_the_digest(session_factory, smtp_server, tmp_path, seed, builder):
    s = _settings(smtp_server, tmp_path)
    await _seed_retro(session_factory, seed, tmp_path)
    excel = daily.default_excel_builder() if builder == "export" else daily.fallback_excel
    assert await daily.run_daily(session_factory, s, now=_today(9, 5), excel_builder=excel) == ["a@example.test"]
    _assert_no_retro(smtp_server.inbox[-1])
    async with session_factory() as ses:
        row = (await ses.execute(select(Notification))).scalar_one()
    assert len(row.payload["deal_ids"]) == 1


async def test_retro_lots_never_reach_a_cohort_mail(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await _store(session_factory, {"cohort": {"mode": "every", "every_hours": 3}})
    await _seed_retro(session_factory, seed, tmp_path)
    assert await _run(session_factory, s, _today(10, 5), daily.default_excel_builder()) == ["a@example.test"]
    _assert_no_retro(smtp_server.inbox[-1])


async def test_a_cohort_of_retro_lots_only_sends_nothing(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await _store(session_factory, {"cohort": {"mode": "every", "every_hours": 3}})
    await seed(ext="RETRO-1", met=5, raw={"retro": True})
    assert await _run(session_factory, s, _today(10, 5)) == []
    assert smtp_server.inbox == []


async def test_retro_lots_never_reach_the_test_mail(session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path)
    await _seed_retro(session_factory, seed, tmp_path)
    async with session_factory() as ses:
        excel = await daily.fallback_excel(ses, s)
        await daily.send_test_mail(ses, s, ["a@example.test"], excel)
    received = smtp_server.inbox[-1]
    assert b"RETRO" not in received.data
    kp = [p.get_content() for p in received.message.iter_attachments() if p.get_filename().startswith("KP-")]
    assert kp == [b"%PDF-live"]


# --- settings API --------------------------------------------------------------------------------------------------

async def test_api_exposes_and_validates_cohort(session_factory):
    import httpx

    from mprobot.web.app import create_app

    s = Settings(_env_file=None, web_login="jury", web_password="s3cret", web_session_secret="k" * 32)
    app = create_app(settings=s, session_factory=session_factory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.post("/api/login", json={"login": "jury", "password": "s3cret"})).status_code == 200
        body = (await client.get("/api/settings")).json()
        assert body["notify"]["cohort"] == {"mode": "daily", "every_hours": 4, "times": []}
        r = await client.put("/api/settings", json={"notify": {"cohort": {"mode": "times",
                                                                          "times": ["18:00", "09:30"]}}})
        assert r.status_code == 200, r.text
        assert r.json()["notify"]["cohort"] == {"mode": "times", "every_hours": 4, "times": ["09:30", "18:00"]}
        assert r.json()["notify"]["min_fit"] == 4
        r = await client.put("/api/settings", json={"notify": {"min_fit": 5}})  # other fields keep the cohort
        assert r.json()["notify"]["cohort"]["mode"] == "times"
        for bad in ({"mode": "every", "every_hours": 0}, {"mode": "times", "times": []}, {"mode": "weekly"},
                    {"times": ["7:00"]}, {"every_hours": 25}, None):
            assert (await client.put("/api/settings", json={"notify": {"cohort": bad}})).status_code == 422, bad
    async with session_factory() as ses:
        stored = await prefs.stored(ses)
    assert (stored.cohort.mode, stored.cohort.times, stored.min_fit) == ("times", ["09:30", "18:00"], 5)
