"""Telegram Bot API sendMessage via httpx, mocked with respx."""

import json
import logging

import httpx
import pytest
import respx

from mprobot.config import Settings
from mprobot.notify import telegram

URL = "https://api.telegram.org/bot123:abc/sendMessage"


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **({"telegram_bot_token": "123:abc", "telegram_chat_id": "-100500"} | kw))


@respx.mock
async def test_send_posts_chat_id_and_text_and_returns_message_id():
    route = respx.post(URL).mock(return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 42}}))
    message_id = await telegram.send_message(_settings(), "Новая сделка 5/5")
    assert message_id == 42
    body = json.loads(route.calls.last.request.content)
    assert body["chat_id"] == "-100500" and body["text"] == "Новая сделка 5/5"
    assert body["disable_web_page_preview"] is True


@respx.mock
async def test_api_error_reports_status_and_error_code_only():
    respx.post(URL).mock(return_value=httpx.Response(
        400, json={"ok": False, "error_code": 400, "description": "chat not found, token 123:abc"}))
    with pytest.raises(telegram.TelegramError) as info:
        await telegram.send_message(_settings(), "x")
    assert str(info.value) == "HTTP 400, error_code 400"


@respx.mock
async def test_transport_error_never_carries_the_url():
    respx.post(URL).mock(side_effect=httpx.ConnectError("boom https://api.telegram.org/bot123:abc/sendMessage"))
    with pytest.raises(telegram.TelegramError) as info:
        await telegram.send_message(_settings(), "x")
    assert "123:abc" not in str(info.value) and info.value.__cause__ is None


@respx.mock
async def test_after_worker_logging_setup_no_log_record_carries_the_token(caplog):
    from mprobot.worker import quiet_http_loggers

    quiet_http_loggers()
    respx.post(URL).mock(return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}))
    with caplog.at_level(logging.DEBUG):
        await telegram.send_message(_settings(), "x")
    assert all("123:abc" not in r.getMessage() for r in caplog.records)


def test_redact_filter_masks_bot_tokens_in_any_record():
    from mprobot.worker import TokenRedactFilter

    record = logging.LogRecord("httpx", logging.INFO, __file__, 1,
                               "HTTP Request: POST %s", ("https://api.telegram.org/bot123:abc-_Z/sendMessage",), None)
    assert TokenRedactFilter().filter(record)
    assert "123:abc" not in record.getMessage() and "/bot***/sendMessage" in record.getMessage()


async def test_disabled_when_not_configured():
    assert not telegram.enabled(_settings(telegram_bot_token=""))
    with pytest.raises(telegram.TelegramError, match="not configured"):
        await telegram.send_message(_settings(telegram_chat_id=""), "x")


def test_long_text_is_truncated_to_api_limit():
    assert len(telegram.clip("я" * 5000)) == telegram.MAX_TEXT


@respx.mock
@pytest.mark.parametrize("result", [{"message_id": "secret-body"}, {}, "raw 123:abc", {"message_id": True}])
async def test_malformed_message_id_raises_sanitized_error(result):
    respx.post(URL).mock(return_value=httpx.Response(200, json={"ok": True, "result": result}))
    with pytest.raises(telegram.TelegramError) as info:
        await telegram.send_message(_settings(), "x")
    assert "secret-body" not in str(info.value) and "123:abc" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_redact_filter_masks_exact_token_in_traceback():
    from mprobot.worker import TokenRedactFilter

    try:
        raise RuntimeError("failed with weird-token-XYZ and bot9:zz")
    except RuntimeError:
        import sys
        record = logging.LogRecord("w", logging.ERROR, __file__, 1, "step failed", None, sys.exc_info())
    assert TokenRedactFilter("weird-token-XYZ").filter(record)
    text = logging.Formatter().format(record)
    assert "weird-token-XYZ" not in text and "bot9:zz" not in text and "RuntimeError" in text


GROUP_URL = "https://api.telegram.org/bot123:abc/sendMediaGroup"


class _File:
    def __init__(self, name: str, content: bytes, mime: str) -> None:
        self.filename, self.content, self.mime = name, content, mime


@respx.mock
async def test_files_go_as_one_album_with_the_html_caption_on_the_last_document():
    route = respx.post(GROUP_URL).mock(return_value=httpx.Response(
        200, json={"ok": True, "result": [{"message_id": 7}, {"message_id": 8}]}))
    files = [_File("КП_СберB2B_1.pdf", b"%PDF", "application/pdf"), _File("КП_СберB2B_1.docx", b"PK", "x/docx")]
    assert await telegram.send_with_files(_settings(), "<b>Новая сделка 5/5</b>", files) == 7
    body = route.calls.last.request.content
    assert b'name="f0"' in body and b'name="f1"' in body
    media = json.loads(route.calls.last.request.content.split(b'name="media"\r\n\r\n')[1].split(b"\r\n--")[0])
    assert [m["media"] for m in media] == ["attach://f0", "attach://f1"]
    assert "caption" not in media[0]
    assert media[1]["caption"] == "<b>Новая сделка 5/5</b>" and media[1]["parse_mode"] == "HTML"


@respx.mock
async def test_no_files_sends_an_html_message():
    route = respx.post(URL).mock(return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 3}}))
    assert await telegram.send_with_files(_settings(), "<b>x</b>", []) == 3
    assert json.loads(route.calls.last.request.content)["parse_mode"] == "HTML"


@respx.mock
async def test_long_caption_goes_as_a_message_before_the_album():
    msg = respx.post(URL).mock(return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}))
    grp = respx.post(GROUP_URL).mock(return_value=httpx.Response(200, json={"ok": True, "result": [{"message_id": 2}]}))
    assert await telegram.send_with_files(_settings(), "x" * 1100, 
        [_File("a.pdf", b"1", "application/pdf"), _File("b.pdf", b"2", "application/pdf")]) == 1
    assert msg.call_count == 1 and grp.call_count == 1
    assert b"caption" not in grp.calls.last.request.content


@respx.mock
async def test_bot_username_from_getme_is_cached():
    telegram._BOT_NAME.clear()
    route = respx.get("https://api.telegram.org/bot123:abc/getMe").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"username": "softline_notify_bot"}}))
    assert await telegram.bot_username(_settings()) == "softline_notify_bot"
    assert await telegram.bot_username(_settings()) == "softline_notify_bot"
    assert route.call_count == 1
    assert await telegram.bot_username(_settings(telegram_bot_token="")) == ""
