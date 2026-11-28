"""Report and instant delivery: albums over the Telegram limit, the size budget, stale КП, partial retries."""

import httpx
import pytest
import respx
from sqlalchemy import select, update

from mprobot.core import stages
from mprobot.db.models import Deal, KpFile, Lot, Quote
from mprobot.notify import cohort, daily, telegram, tg_report
from tests.notify.test_channels import (
    OK,
    OK_GROUP,
    TG,
    _media,
    _notify,
    _rows,
    _settings,
    _stage,
    _store,
    _today,
    fake_excel,
)


def _album_files(request) -> list[bytes]:
    return [part for part in request.content.split(b"\r\n--") if b'filename="' in part]


@respx.mock
async def test_report_with_more_files_than_one_album_sends_them_all(session_factory, smtp_server, tmp_path, seed):
    group = respx.post(TG + "sendMediaGroup").mock(return_value=OK_GROUP)
    await _store(session_factory, {"report": {"telegram": True, "email": False}})
    ids = []
    for i in range(6):  # 6 deals x (pdf + docx) + Excel = 13 files > one album of 10
        ids.append((await seed(ext=f"A-{i}", met=5, kp_files={"pdf": f"%PDF-{i}".encode(),
                                                               "docx": f"PK-{i}".encode()}))[1])
    s = _settings(smtp_server, tmp_path)
    assert await cohort.run_mail(session_factory, s, now=_today(10), excel_builder=fake_excel) == ["telegram:-42"]
    assert group.call_count == 2
    sent = b"".join(c.request.content for c in group.calls)
    for i in range(6):
        assert f"%PDF-{i}".encode() in sent and f"PK-{i}".encode() in sent
    sizes = [len(_media(c.request)) for c in group.calls]
    assert sorted(sizes) == [3, 10] and sum(sizes) == 13
    assert "caption" in _media(group.calls.last.request)[-1]  # the caption goes once, on the last album
    assert not any("caption" in m for m in _media(group.calls[0].request))
    [row] = await _rows(session_factory)
    assert sorted(row.payload["deal_ids"]) == sorted(ids)


@respx.mock
async def test_files_over_the_budget_are_listed_and_their_deal_is_not_recorded(session_factory, smtp_server,
                                                                               tmp_path, seed, monkeypatch):
    group = respx.post(TG + "sendMediaGroup").mock(return_value=OK_GROUP)
    monkeypatch.setattr(daily, "ATTACH_BUDGET", 30)
    await _store(session_factory, {"report": {"telegram": True, "email": False}})
    _, small = await seed(ext="S-1", met=5, kp_files={"pdf": b"%PDF-small"})
    _, big = await seed(ext="B-1", met=4, kp_files={"pdf": b"%PDF-" + b"x" * 100})
    s = _settings(smtp_server, tmp_path)
    assert await cohort.run_mail(session_factory, s, now=_today(10), excel_builder=fake_excel) == ["telegram:-42"]
    cap = _media(group.calls.last.request)[-1]["caption"]
    assert "Не приложены" in cap and "B-1" in cap and len(cap) <= telegram.MAX_CAPTION
    [row] = await _rows(session_factory)
    assert row.payload["deal_ids"] == [small]  # the big deal stays new: its КП goes in a later report


@respx.mock
async def test_a_failed_second_album_is_retried_without_resending_the_first(session_factory, smtp_server, tmp_path,
                                                                            seed):
    calls = {"n": 0}

    def answer(request):
        calls["n"] += 1
        return httpx.Response(502, json={"ok": False}) if calls["n"] == 2 else OK_GROUP
    group = respx.post(TG + "sendMediaGroup").mock(side_effect=answer)
    await _store(session_factory, {"report": {"telegram": True, "email": False}})
    for i in range(6):
        await seed(ext=f"F-{i}", met=5, kp_files={"pdf": f"%PDF-{i}".encode(), "docx": f"PK-{i}".encode()})
    s = _settings(smtp_server, tmp_path)
    now = _today(10)
    assert await cohort.run_mail(session_factory, s, now=now, excel_builder=fake_excel) == []
    assert await cohort.run_mail(session_factory, s, now=now, excel_builder=fake_excel) == ["telegram:-42"]
    assert group.call_count == 3
    assert sum(len(_media(c.request)) for c in group.calls if c.response.status_code == 200) == 13


async def test_only_the_issued_quote_of_the_current_lot_version_is_attached(session_factory, tmp_path, seed):
    s = _settings(type("S", (), {"port": 1})(), tmp_path)
    lot_id, deal_id = await seed(ext="Q-1", met=5, kp_files={"pdf": b"%PDF-q1"})
    async with session_factory() as session:
        pairs = (await session.execute(select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id))).all()
        files, skipped = await daily.kp_attachments(session, s, pairs)
    assert [f.content for f in files] == [b"%PDF-q1"] and skipped == []

    for change in ({"status": "stale"}, {"status": "draft"}, {"status": "superseded"}):
        async with session_factory() as session, session.begin():
            await session.execute(update(Quote).where(Quote.deal_id == deal_id).values(**change))
        async with session_factory() as session:
            pairs = (await session.execute(select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id))).all()
            files, skipped = await daily.kp_attachments(session, s, pairs)
        assert files == [] and any("КП обновляется" in x for x in skipped), change

    async with session_factory() as session, session.begin():  # issued, but for an older version of the lot
        await session.execute(update(Quote).where(Quote.deal_id == deal_id).values(status="issued"))
        await session.execute(update(Lot).where(Lot.id == lot_id).values(content_hash="n" * 64))
    async with session_factory() as session:
        pairs = (await session.execute(select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id))).all()
        files, skipped = await daily.kp_attachments(session, s, pairs)
    assert files == [] and any("КП обновляется" in x for x in skipped)


@respx.mock
async def test_a_stale_kp_deal_is_listed_but_not_recorded_by_the_report(session_factory, smtp_server, tmp_path, seed):
    group = respx.post(TG + "sendDocument").mock(return_value=OK)
    await _store(session_factory, {"report": {"telegram": True, "email": False}})
    _, deal_id = await seed(ext="ST-1", met=5, kp_files={"pdf": b"%PDF-old"})
    async with session_factory() as session, session.begin():
        await session.execute(update(Quote).where(Quote.deal_id == deal_id).values(status="stale"))
    s = _settings(smtp_server, tmp_path)
    assert await cohort.run_mail(session_factory, s, now=_today(10), excel_builder=fake_excel) == ["telegram:-42"]
    body = group.calls.last.request.content
    assert b"%PDF-old" not in body and "КП обновляется".encode() in body
    [row] = await _rows(session_factory)
    assert row.payload["deal_ids"] == []


@respx.mock
async def test_instant_retry_after_a_failed_upload_does_not_resend_the_long_text(session_factory, smtp_server,
                                                                                  tmp_path, seed):
    msg = respx.post(TG + "sendMessage").mock(return_value=httpx.Response(
        200, json={"ok": True, "result": {"message_id": 3}}))
    doc = respx.post(TG + "sendDocument").mock(return_value=httpx.Response(502, json={"ok": False}))
    await _store(session_factory, {"instant": {"telegram": True, "email": False}})
    lot_id, deal_id = await seed(ext="L-1", met=5, kp_files={"pdf": b"%PDF-l1"})
    async with session_factory() as session, session.begin():  # a text over the caption limit
        await session.execute(update(Deal).where(Deal.id == deal_id).values(reason="причина " * 200))
    s = _settings(smtp_server, tmp_path)
    await _notify(session_factory, s)
    assert msg.call_count == 1 and doc.call_count == 1
    assert await _stage(session_factory, lot_id) == stages.KP_READY

    doc.mock(return_value=OK)
    await _notify(session_factory, s)
    assert msg.call_count == 1 and doc.call_count == 2  # only the file is retried
    assert await _stage(session_factory, lot_id) == stages.NOTIFIED
    [row] = [r for r in await _rows(session_factory) if r.channel == "telegram"]
    assert row.status == "sent" and row.payload["message_id"] == 3


@respx.mock
@pytest.mark.parametrize("channel", ["telegram", "email"])
async def test_an_unreadable_kp_file_holds_the_deal_back(session_factory, smtp_server, tmp_path, seed, channel):
    respx.post(TG + "sendDocument").mock(return_value=OK)
    respx.post(TG + "sendMediaGroup").mock(return_value=OK_GROUP)
    await _store(session_factory, {"report": {"telegram": channel == "telegram", "email": channel == "email"}})
    await seed(ext="U-1", met=5, kp_files={"pdf": b"%PDF-gone"})
    s = _settings(smtp_server, tmp_path)
    async with session_factory() as session:
        [rel] = (await session.execute(select(KpFile.path).where(KpFile.kind == "pdf"))).scalars().all()
    daily.stored_file(s, rel).unlink()  # a read failure (OSError): the КП is not delivered
    assert await cohort.run_mail(session_factory, s, now=_today(10), excel_builder=fake_excel)
    rows = [r for r in await _rows(session_factory) if r.channel == channel and r.status == "sent"]
    assert rows and all(r.payload.get("deal_ids") == [] for r in rows), [(r.event, r.payload) for r in rows]


@respx.mock
async def test_instant_retry_with_the_kp_gone_does_not_resend_the_text(session_factory, smtp_server, tmp_path, seed):
    msg = respx.post(TG + "sendMessage").mock(return_value=httpx.Response(
        200, json={"ok": True, "result": {"message_id": 3}}))
    doc = respx.post(TG + "sendDocument").mock(return_value=httpx.Response(502, json={"ok": False}))
    await _store(session_factory, {"instant": {"telegram": True, "email": False}})
    lot_id, deal_id = await seed(ext="G-1", met=5, kp_files={"pdf": b"%PDF-g1"})
    async with session_factory() as session, session.begin():  # a text over the caption limit
        await session.execute(update(Deal).where(Deal.id == deal_id).values(reason="причина " * 200))
    s = _settings(smtp_server, tmp_path)
    await _notify(session_factory, s)
    assert msg.call_count == 1 and doc.call_count == 1
    (tmp_path / "kp" / "G-1.pdf").unlink()  # the КП is unavailable on the retry
    doc.mock(return_value=OK)
    await _notify(session_factory, s)
    assert msg.call_count == 1 and doc.call_count == 1  # the text is not sent again
    assert await _stage(session_factory, lot_id) == stages.KP_READY  # a failed attempt: retried later
    [row] = [r for r in await _rows(session_factory) if r.channel == "telegram"]
    assert row.status != "sent"


def test_report_caption_lists_skipped_files_within_the_limit():
    from mprobot.config import Settings
    from tests.notify.test_channels import _lot

    lots = [(_lot(external_id=str(i)), Deal(id=i, met=5)) for i in range(40)]
    cap = tg_report.caption(Settings(_env_file=None), _today(10), lots, [f"KP-{i}.pdf (превышен размер)" * 3
                                                                         for i in range(40)])
    assert len(cap) <= telegram.MAX_CAPTION and "Не приложены" in cap and "KP-0.pdf" in cap
