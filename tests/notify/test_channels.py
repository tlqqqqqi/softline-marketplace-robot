"""Both channels carry both kinds: notify.instant (a message per new deal) and notify.report (the scheduled report)."""

import html
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
import respx
from pydantic import ValidationError
from sqlalchemy import select, update

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Deal, Lot, Notification, Setting
from mprobot.notify import cohort, daily, instant_mail, prefs, telegram, tg_report
from mprobot.notify import stage as notify_stage
from mprobot.worker import Worker

MSK = timezone(timedelta(hours=3))
TG = "https://api.telegram.org/bot1:t/"
OK = httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})
OK_GROUP = httpx.Response(200, json={"ok": True, "result": [{"message_id": 8}, {"message_id": 9}]})


def _settings(smtp, tmp_path, **kw):
    base = dict(_env_file=None, telegram_bot_token="1:t", telegram_chat_id="-42", public_base_url="https://stand.test",
                smtp_host="127.0.0.1", smtp_port=smtp.port, smtp_password="", smtp_mode="catcher",
                recipient="a@example.test,b@example.test", daily_mail_hour_msk=9, data_dir=tmp_path, fit_threshold=4)
    return Settings(**(base | kw))


async def fake_excel(session, settings):
    return b"PK-excel"


async def _store(sf, value):
    async with sf() as s, s.begin():
        await s.merge(Setting(key=prefs.KEY, value=value))


async def _notify(sf, settings):
    worker = Worker(settings, sf, handlers={"notify": notify_stage.handle}, descriptors={})
    return await worker.run_step(stages.STEP_BY_NAME["notify"])


async def _stage(sf, lot_id):
    async with sf() as s:
        return (await s.get(Lot, lot_id)).stage


async def _back_to_kp_ready(sf, lot_id):
    async with sf() as s, s.begin():
        await s.execute(update(Lot).where(Lot.id == lot_id).values(stage=stages.KP_READY))


async def _rows(sf):
    async with sf() as s:
        return (await s.execute(select(Notification).order_by(Notification.id))).scalars().all()


def _files(received) -> dict[str, bytes]:
    return {p.get_filename(): p.get_content() for p in received.message.iter_attachments()}


def _form(request) -> bytes:
    return request.content


# --- settings ------------------------------------------------------------------------------------------------------

def test_defaults_reproduce_todays_routing():
    p = prefs.NotifySettings()
    assert (p.instant.telegram, p.instant.email, p.report.telegram, p.report.email) == (True, False, False, True)
    assert prefs.instant_telegram(p) and not prefs.instant_email(p)
    assert not prefs.report_telegram(p) and prefs.report_email(p)


def test_master_switch_disables_both_kinds_and_extra_keys_are_rejected():
    p = prefs.NotifySettings(telegram=False, email=False, instant={"telegram": True, "email": True},
                             report={"telegram": True, "email": True})
    assert not any([prefs.instant_telegram(p), prefs.instant_email(p), prefs.report_telegram(p),
                    prefs.report_email(p)])
    assert prefs.NotifySettings(instant={"email": True}).instant.telegram is True  # missing sub-field -> default
    for bad in ({"instant": {"sms": True}}, {"report": {"telegram": "maybe"}}, {"instant": None}):
        with pytest.raises(ValidationError):
            prefs.NotifySettings(**bad)


# --- Telegram transport: one file, HTML never cut, safe links -------------------------------------------------------

class _File:
    def __init__(self, name, content, mime="application/pdf"):
        self.filename, self.content, self.mime = name, content, mime


def _tg_only(**kw):
    return Settings(_env_file=None, telegram_bot_token="1:t", telegram_chat_id="-42", **kw)


@respx.mock
async def test_one_file_goes_as_send_document_with_the_html_caption():
    doc = respx.post(TG + "sendDocument").mock(return_value=OK)
    group = respx.post(TG + "sendMediaGroup").mock(return_value=OK_GROUP)
    assert await telegram.send_with_files(_tg_only(), "<b>Новая</b>", [_File("КП.pdf", b"%PDF")]) == 7
    assert group.call_count == 0 and doc.call_count == 1
    body = _form(doc.calls.last.request)
    assert b'name="document"; filename=' in body and b"%PDF" in body
    assert b'name="caption"\r\n\r\n<b>' in body and b'name="parse_mode"\r\n\r\nHTML' in body


@respx.mock
async def test_one_file_with_a_long_caption_sends_the_text_first_then_the_bare_document():
    msg = respx.post(TG + "sendMessage").mock(return_value=httpx.Response(
        200, json={"ok": True, "result": {"message_id": 1}}))
    doc = respx.post(TG + "sendDocument").mock(return_value=OK)
    assert await telegram.send_with_files(_tg_only(), "x" * 1100, [_File("a.pdf", b"1")]) == 1
    assert msg.call_count == 1 and doc.call_count == 1 and b"caption" not in _form(doc.calls.last.request)


@respx.mock
async def test_html_over_the_message_limit_is_sent_as_visible_text_not_cut():
    route = respx.post(TG + "sendMessage").mock(return_value=OK)
    await telegram.send_message(_tg_only(), "<b>" + "&amp;" * 1000 + "</b>", html=True)
    body = json.loads(route.calls.last.request.content)
    assert "parse_mode" not in body and body["text"] == "&" * 1000


def _lot(**kw):
    base = dict(platform="p", external_id="e1", title="T", url="https://x.test/1", customer_name="C",
                nmc=Decimal("100"), kp_deadline=None, raw={"feed_title": "Площадка", "number": "1"})
    return Lot(**(base | kw))


def _balanced(text: str) -> bool:
    if text.count("<b>") != text.count("</b>") or text.count("<a ") != text.count("</a>"):
        return False
    # every & starts a complete entity
    return all(re.match(r"&(amp|lt|gt|quot|#x27);", text[i:]) for i in range(len(text)) if text[i] == "&")


def test_huge_title_and_reason_are_truncated_before_escaping_and_the_text_fits():
    lot = _lot(title="<&>" * 3000)
    deal = Deal(id=1, met=5, reason='"&"' * 3000)
    text = notify_stage.render(lot, deal, Settings(_env_file=None, public_base_url="https://stand.test"))
    assert len(text) <= telegram.MAX_TEXT and _balanced(text)
    assert "Открыть сделку" in text  # the reason went first, the links stayed


def test_links_only_with_http_or_https_scheme():
    settings = Settings(_env_file=None, public_base_url="javascript:alert(1)//")
    lot = _lot(url="javascript:alert(1)")
    deal = Deal(id=1, met=5)
    assert notify_stage.deal_links(lot, deal, settings) == []
    assert "href" not in notify_stage.render(lot, deal, settings)
    assert "href" not in daily.render_html(settings, datetime.now(MSK), [(lot, deal)], [])
    ok = notify_stage.deal_links(_lot(url="HTTPS://x.test/a"), deal, Settings(_env_file=None,
                                                                              public_base_url="http://s.test"))
    assert [t for t, _ in ok] == ["Открыть сделку", "Источник"]


# --- instant e-mail ------------------------------------------------------------------------------------------------

@respx.mock
async def test_instant_email_goes_to_every_recipient_once_with_kp_and_no_excel(session_factory, smtp_server,
                                                                               tmp_path, seed):
    tg = respx.post(TG + "sendDocument").mock(return_value=OK)
    await _store(session_factory, {"instant": {"telegram": True, "email": True}})
    lot_id, deal_id = await seed(ext="I-1", met=5, kp_files={"pdf": b"%PDF-1"})
    s = _settings(smtp_server, tmp_path)
    assert await _notify(session_factory, s) == 1
    assert tg.call_count == 1
    assert sorted(r.rcpt_to[0] for r in smtp_server.inbox) == ["a@example.test", "b@example.test"]
    msg = smtp_server.inbox[0].message
    assert msg["Subject"] == "Новая сделка 5/5: Лицензии Kaspersky I-1"
    files = _files(smtp_server.inbox[0])
    assert list(files.values()) == [b"%PDF-1"] and not any(f.endswith(".xlsx") for f in files)
    assert f"https://stand.test/deals/{deal_id}" in msg.get_body(("html",)).get_content()
    assert await _stage(session_factory, lot_id) == stages.NOTIFIED
    keys = {r.idempotency_key for r in await _rows(session_factory) if r.channel == "email"}
    assert keys == {f"email:{a}:deal:{deal_id}:qualified" for a in ("a@example.test", "b@example.test")}

    await _back_to_kp_ready(session_factory, lot_id)  # e.g. a КП re-render: nothing is re-sent
    await _notify(session_factory, s)
    assert len(smtp_server.inbox) == 2 and tg.call_count == 1
    assert await _stage(session_factory, lot_id) == stages.NOTIFIED


async def test_instant_email_works_without_telegram_and_skips_retro(session_factory, smtp_server, tmp_path, seed):
    await _store(session_factory, {"instant": {"telegram": False, "email": True}})
    lot_id, _ = await seed(ext="I-2", met=5)
    retro_id, _ = await seed(ext="I-R", met=5, raw={"retro": True})
    await _notify(session_factory, _settings(smtp_server, tmp_path, telegram_bot_token=""))
    assert [r.message["Subject"] for r in smtp_server.inbox] == ["Новая сделка 5/5: Лицензии Kaspersky I-2"] * 2
    assert await _stage(session_factory, lot_id) == stages.NOTIFIED
    assert await _stage(session_factory, retro_id) == stages.NOTIFIED


async def test_instant_email_waits_in_quiet_hours(session_factory, smtp_server, tmp_path, seed):
    now = datetime.now(MSK)
    start, end = (now - timedelta(hours=1)).strftime("%H:%M"), (now + timedelta(hours=1)).strftime("%H:%M")
    await _store(session_factory, {"instant": {"telegram": False, "email": True}, "quiet_start": start,
                                   "quiet_end": end, "urgent_always": False})
    lot_id, _ = await seed(ext="I-Q", met=5)
    await _notify(session_factory, _settings(smtp_server, tmp_path))
    assert smtp_server.inbox == [] and await _rows(session_factory) == []
    assert await _stage(session_factory, lot_id) == stages.KP_READY


@respx.mock
async def test_telegram_failure_does_not_block_the_mail_and_the_lot_waits_for_both(session_factory, smtp_server,
                                                                                   tmp_path, seed):
    tg = respx.post(TG + "sendMessage").mock(return_value=httpx.Response(502, json={"ok": False}))
    await _store(session_factory, {"instant": {"telegram": True, "email": True}})
    lot_id, _ = await seed(ext="I-F", met=5)
    s = _settings(smtp_server, tmp_path, recipient="a@example.test")
    await _notify(session_factory, s)
    assert len(smtp_server.inbox) == 1 and tg.call_count == 1
    assert await _stage(session_factory, lot_id) == stages.KP_READY  # Telegram retries next tick

    tg.mock(return_value=OK)
    await _notify(session_factory, s)
    assert tg.call_count == 2 and len(smtp_server.inbox) == 1  # the mail is not re-sent
    assert await _stage(session_factory, lot_id) == stages.NOTIFIED


@respx.mock
async def test_mail_failure_does_not_block_telegram(session_factory, smtp_server, tmp_path, seed):
    tg = respx.post(TG + "sendMessage").mock(return_value=OK)
    await _store(session_factory, {"instant": {"telegram": True, "email": True}})
    lot_id, _ = await seed(ext="I-M", met=5)
    s = _settings(smtp_server, tmp_path, recipient="a@example.test")
    smtp_server.reject_data = True
    await _notify(session_factory, s)
    assert tg.call_count == 1 and smtp_server.inbox == []
    assert await _stage(session_factory, lot_id) == stages.KP_READY
    [mail] = [r for r in await _rows(session_factory) if r.channel == "email"]
    assert (mail.status, mail.event) == ("failed", instant_mail.EVENT)

    smtp_server.reject_data = False
    await _notify(session_factory, s)
    assert tg.call_count == 1 and len(smtp_server.inbox) == 1
    assert await _stage(session_factory, lot_id) == stages.NOTIFIED


# --- Telegram report -----------------------------------------------------------------------------------------------

def _today(h, days=0):
    return (datetime.now(MSK) + timedelta(days=days)).replace(hour=h, minute=0, second=0, microsecond=0)


def _media(request) -> list[dict]:
    return json.loads(request.content.split(b'name="media"\r\n\r\n')[1].split(b"\r\n--")[0])


@respx.mock
async def test_daily_report_goes_to_telegram_as_one_album_with_a_caption(session_factory, smtp_server, tmp_path,
                                                                         seed):
    group = respx.post(TG + "sendMediaGroup").mock(return_value=OK_GROUP)
    await _store(session_factory, {"report": {"telegram": True, "email": False}})
    await seed(ext="R-1", met=5, kp_files={"pdf": b"%PDF-r1"})
    await seed(ext="R-2", met=4)
    await seed(ext="R-X", met=5, raw={"retro": True})
    s = _settings(smtp_server, tmp_path)
    now = _today(10)
    assert await cohort.run_mail(session_factory, s, now=now, excel_builder=fake_excel) == ["telegram:-42"]
    assert smtp_server.inbox == []  # report e-mail is off
    assert group.call_count == 1
    req = group.calls.last.request
    assert f'filename="sdelki-{now:%Y-%m-%d}.xlsx"'.encode() in req.content and b"%PDF-r1" in req.content
    cap = _media(req)[-1]["caption"]
    assert _media(req)[-1]["parse_mode"] == "HTML" and len(cap) <= telegram.MAX_CAPTION
    assert "Новых подходящих сделок: <b>2</b>" in cap
    assert "5/5 Лицензии Kaspersky R-1" in cap and "4/5 Лицензии Kaspersky R-2" in cap and "R-X" not in cap
    assert '<a href="https://stand.test/deals">Список сделок</a>' in cap
    [row] = await _rows(session_factory)
    assert (row.channel, row.event, row.idempotency_key) == ("telegram", tg_report.EVENT,
                                                             f"telegram:-42:report:daily:{now:%Y-%m-%d}")

    # later that day: no second report; next day with nothing new: nothing at all
    assert await cohort.run_mail(session_factory, s, now=now + timedelta(hours=5), excel_builder=fake_excel) == []
    assert await cohort.run_mail(session_factory, s, now=_today(10, days=1), excel_builder=fake_excel) == []
    assert group.call_count == 1 and len(await _rows(session_factory)) == 1


@respx.mock
async def test_cohort_window_report_also_goes_to_telegram_and_mail_both(session_factory, smtp_server, tmp_path,
                                                                        seed):
    doc = respx.post(TG + "sendDocument").mock(return_value=OK)
    await _store(session_factory, {"report": {"telegram": True, "email": True},
                                   "cohort": {"mode": "every", "every_hours": 4}})
    await seed(ext="W-1", met=5)
    s = _settings(smtp_server, tmp_path, recipient="a@example.test")
    now = _today(9)
    sent = await cohort.run_mail(session_factory, s, now=now, excel_builder=fake_excel)
    assert sent == ["a@example.test", "telegram:-42"]
    assert doc.call_count == 1  # Excel only: one document
    keys = {r.idempotency_key for r in await _rows(session_factory) if r.channel == "telegram"}
    assert keys == {f"telegram:-42:report:every4:{now:%Y-%m-%d}T08:00"}


def test_report_caption_fits_the_limit_with_many_deals():
    lots = [(_lot(title=f"<{i}>" * 40, external_id=str(i)), Deal(id=i, met=5)) for i in range(60)]
    cap = tg_report.caption(Settings(_env_file=None, public_base_url="https://stand.test"), datetime.now(MSK), lots)
    assert len(cap) <= telegram.MAX_CAPTION and _balanced(cap)
    assert re.search(r"и ещё \d+", cap) and "Список сделок" in cap
    assert "Новых подходящих сделок: <b>60</b>" in cap and html.escape("<0>") in cap


@respx.mock
async def test_both_kinds_off_send_nothing(session_factory, smtp_server, tmp_path, seed):
    route = respx.route(host="api.telegram.org").mock(return_value=OK)
    await _store(session_factory, {"instant": {"telegram": False, "email": False},
                                   "report": {"telegram": False, "email": False}})
    lot_id, _ = await seed(ext="Z-1", met=5)
    s = _settings(smtp_server, tmp_path)
    await _notify(session_factory, s)
    assert await cohort.run_mail(session_factory, s, now=_today(10), excel_builder=fake_excel) == []
    assert route.call_count == 0 and smtp_server.inbox == [] and await _rows(session_factory) == []
    assert await _stage(session_factory, lot_id) == stages.NOTIFIED


# --- recipient history compares normalized addresses --------------------------------------------------------------

async def test_recapitalized_recipient_does_not_get_old_deals_again(session_factory, smtp_server, tmp_path, seed):
    await seed(ext="H-1", met=5)
    now = _today(10)
    s = _settings(smtp_server, tmp_path, recipient="a@example.test")
    assert await daily.run_daily(session_factory, s, now=now, excel_builder=fake_excel) == ["a@example.test"]
    async with session_factory() as ses:
        assert await daily.new_deals(ses, s, " A@Example.TEST ", now + timedelta(days=1)) == []
