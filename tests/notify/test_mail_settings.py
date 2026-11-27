"""Report recipients edited in the web app (settings key `mail_recipients`) and the "send a test e-mail" button."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.db.models import Notification, Setting
from mprobot.notify import daily
from mprobot.web.app import create_app
from mprobot.web.schemas import SettingsIn
from tests.notify.conftest import SERVER_SECRET

MSK = timezone(timedelta(hours=3))


def _settings(smtp, tmp_path, **kw):
    base = dict(_env_file=None, smtp_host="127.0.0.1", smtp_port=smtp.port, smtp_password="",
                recipient="env@example.test", daily_mail_hour_msk=9, data_dir=tmp_path, fit_threshold=4,
                smtp_mode="catcher", web_login="jury", web_password="s3cret", web_session_secret="k" * 32,
                public_base_url="https://robot.example")
    return Settings(**(base | kw))


async def fake_excel(session, settings):
    return b"PK-excel"


async def _store(session_factory, value):
    async with session_factory() as s, s.begin():
        await s.merge(Setting(key="mail_recipients", value=value))


def test_recipients_are_validated_deduplicated_and_capped():
    s = SettingsIn(mail_recipients=[" A@example.test ", "a@example.test", "b@example.test", ""])
    assert s.mail_recipients == ["A@example.test", "b@example.test"]
    assert SettingsIn(mail_recipients=[]).mail_recipients == []
    for bad in (["not-an-address"], ["a@b"], ["a b@example.test"], ["x@example.test, y@example.test"]):
        with pytest.raises(ValidationError):
            SettingsIn(mail_recipients=bad)
    with pytest.raises(ValidationError):
        SettingsIn(mail_recipients=[f"u{i}@example.test" for i in range(11)])


async def test_daily_goes_to_stored_recipients_and_an_empty_list_turns_mail_off(session_factory, smtp_server,
                                                                                 tmp_path):
    s = _settings(smtp_server, tmp_path)
    now = datetime(2026, 11, 28, 9, 5, tzinfo=MSK)
    await _store(session_factory, ["db@example.test"])
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == ["db@example.test"]
    assert [r.rcpt_to for r in smtp_server.inbox] == [["db@example.test"]]

    # the same Settings object (a running worker) picks up the edit on its next call
    await _store(session_factory, [])
    assert await daily.run_daily(session_factory, s, now=now + timedelta(days=1), excel_builder=fake_excel) == []
    assert len(smtp_server.inbox) == 1


async def test_daily_falls_back_to_env_recipients_without_the_key(session_factory, smtp_server, tmp_path):
    s = _settings(smtp_server, tmp_path)
    now = datetime(2026, 11, 28, 9, 5, tzinfo=MSK)
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == ["env@example.test"]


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


async def test_settings_show_recipients_sender_and_configured_never_the_key(client_for, smtp_server, tmp_path):
    client = await client_for(_settings(smtp_server, tmp_path, smtp_mode="auto", smtp_password="re_secret_key",
                                        mail_from="robot@example.test"))
    body = (await client.get("/api/settings")).json()
    assert body["mail_recipients"] == ["env@example.test"]
    assert body["mail_from"] == "robot@example.test" and body["mail_configured"] is True
    assert "re_secret_key" not in str(body)

    r = await client.put("/api/settings", json={"mail_recipients": ["x@example.test", "y@example.test"]})
    assert r.status_code == 200 and r.json()["mail_recipients"] == ["x@example.test", "y@example.test"]
    assert (await client.put("/api/settings", json={"mail_recipients": []})).json()["mail_recipients"] == []
    assert (await client.put("/api/settings", json={"mail_recipients": ["bad"]})).status_code == 422
    # read-only fields are not accepted on PUT
    assert (await client.put("/api/settings", json={"mail_from": "evil@example.test"})).status_code == 422


async def test_settings_report_mail_not_configured_without_key(client_for, smtp_server, tmp_path):
    client = await client_for(_settings(smtp_server, tmp_path, smtp_mode="auto", smtp_password="", mail_from=""))
    body = (await client.get("/api/settings")).json()
    assert body["mail_configured"] is False and body["mail_from"] == ""


async def test_test_mail_sends_excel_and_latest_kp_without_a_digest_row(client_for, smtp_server, tmp_path, seed,
                                                                        session_factory):
    for i in range(4):
        await seed(ext=f"T-{i}", met=5, kp_files={"pdf": f"%PDF-{i}".encode(), "docx": f"PK-{i}".encode()})
    await seed(ext="NOKP", met=5)
    client = await client_for(_settings(smtp_server, tmp_path, daily_mail_hour_msk=8))
    await client.put("/api/settings", json={"mail_recipients": ["a@example.test", "b@example.test"]})

    r = await client.post("/api/mail/test")
    assert r.status_code == 200, r.text
    assert r.json() == {"sent_to": ["a@example.test", "b@example.test"]}
    assert len(smtp_server.inbox) == 1 and smtp_server.inbox[0].rcpt_to == ["a@example.test", "b@example.test"]
    msg = smtp_server.inbox[0].message
    assert msg["Subject"] == "Тест: отчёт робота по сделкам"
    body = msg.get_body(("plain",)).get_content()
    assert "08:00 МСК" in body and "Excel" in body and "КП" in body
    files = {p.get_filename(): p.get_content() for p in msg.iter_attachments()}
    assert sum(1 for f in files if f.endswith(".xlsx")) == 1
    kp = sorted(v for k, v in files.items() if k.startswith("KP-"))
    assert kp == sorted([b"%PDF-1", b"%PDF-2", b"%PDF-3", b"PK-1", b"PK-2", b"PK-3"])  # the 3 latest deals
    async with session_factory() as s:
        assert (await s.execute(select(Notification))).scalars().all() == []

    # at most one per 30 s
    again = await client.post("/api/mail/test")
    assert again.status_code == 429 and "30" in again.json()["detail"]
    assert len(smtp_server.inbox) == 1


async def test_test_mail_errors_are_short_and_russian(client_for, smtp_server, tmp_path, session_factory):
    anon = httpx.AsyncClient(transport=httpx.ASGITransport(
        app=create_app(settings=_settings(smtp_server, tmp_path), session_factory=session_factory)),
        base_url="http://t")
    assert (await anon.post("/api/mail/test")).status_code == 401
    await anon.aclose()

    client = await client_for(_settings(smtp_server, tmp_path))
    await client.put("/api/settings", json={"mail_recipients": []})
    r = await client.post("/api/mail/test")
    assert r.status_code == 400 and "получател" in r.json()["detail"]

    off = await client_for(_settings(smtp_server, tmp_path, smtp_mode="auto", smtp_password="", mail_from=""))
    r = await off.post("/api/mail/test")
    assert r.status_code == 400 and "не настроена" in r.json()["detail"]

    await client.put("/api/settings", json={"mail_recipients": ["a@example.test"]})
    smtp_server.reject_data = True
    bad = await client_for(_settings(smtp_server, tmp_path))
    r = await bad.post("/api/mail/test")
    assert r.status_code == 502 and SERVER_SECRET not in r.text and "Не удалось отправить" in r.json()["detail"]
