"""Daily e-mail: one per recipient per MSK date, Excel + КП files of new deals attached."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from mprobot.config import Settings
from mprobot.db.models import Notification
from mprobot.notify import daily

MSK = timezone(timedelta(hours=3))


def _settings(smtp, tmp_path, **kw):
    base = dict(_env_file=None, smtp_host="127.0.0.1", smtp_port=smtp.port, smtp_password="",
                recipient="a@example.test,b@example.test", daily_mail_hour_msk=9, data_dir=tmp_path,
                fit_threshold=4)
    return Settings(**(base | kw))


async def fake_excel(session, settings):
    return b"PK-excel"


async def test_nothing_before_the_hour(session_factory, smtp_server, tmp_path):
    s = _settings(smtp_server, tmp_path)
    sent = await daily.run_daily(session_factory, s, now=datetime(2026, 11, 28, 8, 59, tzinfo=MSK),
                                 excel_builder=fake_excel)
    assert sent == [] and smtp_server.inbox == []


async def test_one_mail_per_recipient_per_msk_date_with_excel_and_kp(session_factory, smtp_server, tmp_path, seed):
    now = datetime(2026, 11, 28, 9, 5, tzinfo=MSK)
    await seed(ext="N-1", met=5, kp_files={"pdf": b"%PDF-new", "docx": b"PK-docx"}, created_at=now - timedelta(hours=3))
    await seed(ext="N-2", met=2, created_at=now - timedelta(hours=3))  # below the fit threshold: not in the digest
    await seed(ext="N-0", met=5, created_at=now - timedelta(days=2))  # older than the first window
    s = _settings(smtp_server, tmp_path)
    sent = await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel)
    assert sorted(sent) == ["a@example.test", "b@example.test"]
    assert sorted(r.rcpt_to[0] for r in smtp_server.inbox) == ["a@example.test", "b@example.test"]
    msg = smtp_server.inbox[0].message
    files = {p.get_filename(): p.get_content() for p in msg.iter_attachments()}
    assert files[f"sdelki-{now:%Y-%m-%d}.xlsx"] == b"PK-excel"
    kp = {k: v for k, v in files.items() if k.startswith("KP-")}
    assert sorted(kp.values()) == [b"%PDF-new", b"PK-docx"]
    body = msg.get_body(("plain",)).get_content()
    assert "N-1" in body and "N-2" not in body and "N-0" not in body

    # later the same MSK day: no second mail
    assert await daily.run_daily(session_factory, s, now=now + timedelta(hours=10), excel_builder=fake_excel) == []
    assert len(smtp_server.inbox) == 2
    async with session_factory() as ses:
        rows = (await ses.execute(select(Notification))).scalars().all()
    assert {(r.channel, r.event, r.status, r.attempts) for r in rows} == {("email", daily.EVENT_DAILY, "sent", 1)}
    assert {r.idempotency_key for r in rows} == {f"email:{a}:{now:%Y-%m-%d}" for a in ("a@example.test",
                                                                                         "b@example.test")}

    # next MSK date: a new digest, and N-1 is no longer new
    nxt = await daily.run_daily(session_factory, s, now=now + timedelta(days=1), excel_builder=fake_excel)
    assert len(nxt) == 2
    body2 = smtp_server.inbox[-1].message.get_body(("plain",)).get_content()
    assert "N-1" not in body2
    assert not [p for p in smtp_server.inbox[-1].message.iter_attachments() if p.get_filename().startswith("KP-")]


async def test_failure_is_counted_and_retried(session_factory, smtp_server, tmp_path):
    s = _settings(smtp_server, tmp_path, recipient="a@example.test")
    now = datetime(2026, 11, 28, 9, 0, tzinfo=MSK)
    smtp_server.reject_data = True
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == []
    async with session_factory() as ses:
        row = (await ses.execute(select(Notification))).scalar_one()
    assert (row.status, row.attempts) == ("failed", 1) and row.last_error
    smtp_server.reject_data = False
    assert await daily.run_daily(session_factory, s, now=now + timedelta(minutes=1), excel_builder=fake_excel) == \
        ["a@example.test"]
    for _ in range(3):
        await daily.run_daily(session_factory, s, now=now + timedelta(minutes=2), excel_builder=fake_excel)
    assert len(smtp_server.inbox) == 1


async def test_off_without_recipients(session_factory, smtp_server, tmp_path):
    s = _settings(smtp_server, tmp_path, recipient="")
    assert await daily.run_daily(session_factory, s, now=datetime(2026, 11, 28, 12, tzinfo=MSK)) == []


async def test_fallback_excel_builder_produces_a_workbook(session_factory, tmp_path, seed):
    import io

    from openpyxl import load_workbook

    await seed(ext="X-1", met=5)
    s = Settings(_env_file=None, data_dir=tmp_path)
    async with session_factory() as ses:
        data = await daily.fallback_excel(ses, s)
    ws = load_workbook(io.BytesIO(data)).active
    values = [c.value for row in ws.iter_rows() for c in row]
    assert "Лицензии Kaspersky X-1" in values
