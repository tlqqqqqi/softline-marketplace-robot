"""Daily e-mail: one per recipient per MSK date, Excel + КП files of new deals attached."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from mprobot.config import Settings
from mprobot.db.models import Deal, KpFile, Notification
from mprobot.notify import daily
from tests.notify.conftest import SERVER_SECRET

MSK = timezone(timedelta(hours=3))


def _settings(smtp, tmp_path, **kw):
    base = dict(_env_file=None, smtp_host="127.0.0.1", smtp_port=smtp.port, smtp_password="",
                recipient="a@example.test,b@example.test", daily_mail_hour_msk=9, data_dir=tmp_path,
                fit_threshold=4, smtp_mode="catcher")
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
    await seed(ext="N-0", met=5, deadline_in=timedelta(days=-365))  # deadline passed: not actionable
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


async def test_failure_is_counted_and_retried(session_factory, smtp_server, tmp_path, caplog):
    s = _settings(smtp_server, tmp_path, recipient="a@example.test")
    now = datetime(2026, 11, 28, 9, 0, tzinfo=MSK)
    smtp_server.reject_data = True
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == []
    async with session_factory() as ses:
        row = (await ses.execute(select(Notification))).scalar_one()
    assert (row.status, row.attempts) == ("failed", 1) and "554" in row.last_error
    assert SERVER_SECRET not in row.last_error
    smtp_server.reject_data = False
    assert await daily.run_daily(session_factory, s, now=now + timedelta(minutes=1), excel_builder=fake_excel) == \
        ["a@example.test"]
    for _ in range(3):
        await daily.run_daily(session_factory, s, now=now + timedelta(minutes=2), excel_builder=fake_excel)
    assert len(smtp_server.inbox) == 1
    assert all(SERVER_SECRET not in r.getMessage() for r in caplog.records)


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


def _body(received) -> str:
    return received.message.get_body(("plain",)).get_content()


async def test_a_deal_that_qualifies_late_or_commits_late_still_reaches_the_next_digest(
        session_factory, smtp_server, tmp_path, seed):
    s = _settings(smtp_server, tmp_path, recipient="a@example.test")
    day1 = datetime(2026, 11, 28, 9, 5, tzinfo=MSK)
    # created long before the digest, scored below the threshold at first
    _, rescored = await seed(ext="R-1", met=2, created_at=day1 - timedelta(days=5))
    assert await daily.run_daily(session_factory, s, now=day1, excel_builder=fake_excel) == ["a@example.test"]
    assert "R-1" not in _body(smtp_server.inbox[-1])
    # after the digest: R-1 is re-scored 5/5, and L-1 commits with a created_at before the digest time
    async with session_factory() as ses, ses.begin():
        await ses.execute(update(Deal).where(Deal.id == rescored).values(met=5))
    await seed(ext="L-1", met=5, created_at=day1 - timedelta(minutes=1))
    await daily.run_daily(session_factory, s, now=day1 + timedelta(days=1), excel_builder=fake_excel)
    body = _body(smtp_server.inbox[-1])
    assert "R-1" in body and "L-1" in body
    # and neither is repeated on the third day
    await daily.run_daily(session_factory, s, now=day1 + timedelta(days=2), excel_builder=fake_excel)
    body3 = _body(smtp_server.inbox[-1])
    assert "R-1" not in body3 and "L-1" not in body3
    async with session_factory() as ses:
        rows = (await ses.execute(select(Notification).order_by(Notification.id))).scalars().all()
    assert [len(r.payload["deal_ids"]) for r in rows] == [0, 2, 0]


async def test_kp_files_outside_the_data_dir_are_never_attached(session_factory, smtp_server, tmp_path, seed,
                                                                 caplog):
    data = tmp_path / "data"
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF-outside")
    s = _settings(smtp_server, data, recipient="a@example.test")
    now = datetime(2026, 11, 28, 9, 5, tzinfo=MSK)
    await seed(ext="P-1", met=5, kp_files={"pdf": b"%PDF-ok"}, data_dir=data, created_at=now - timedelta(hours=1))
    (data / "kp").mkdir(parents=True, exist_ok=True)
    (data / "kp" / "link.pdf").symlink_to(outside)
    bad = {"P-2": str(outside), "P-3": "../secret.pdf", "P-4": "kp/link.pdf"}
    for ext, path in bad.items():
        await seed(ext=ext, met=5, kp_files={"docx": b"PK"}, data_dir=data, created_at=now - timedelta(hours=1))
        async with session_factory() as ses, ses.begin():
            await ses.execute(update(KpFile).where(KpFile.path == f"kp/{ext}.docx").values(path=path))
    with caplog.at_level("WARNING"):
        await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel)
    msg = smtp_server.inbox[-1].message
    contents = [p.get_content() for p in msg.iter_attachments() if p.get_filename().startswith("KP-")]
    assert contents == [b"%PDF-ok"]
    assert b"%PDF-outside" not in smtp_server.inbox[-1].data
    assert sum("outside the data dir" in r.getMessage() for r in caplog.records) == 3
