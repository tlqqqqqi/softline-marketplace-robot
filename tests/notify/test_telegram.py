"""Telegram Bot API sendMessage via httpx, mocked with respx."""

import json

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
async def test_api_error_raises_with_description():
    respx.post(URL).mock(return_value=httpx.Response(400, json={"ok": False, "description": "chat not found"}))
    with pytest.raises(telegram.TelegramError, match="chat not found"):
        await telegram.send_message(_settings(), "x")


async def test_disabled_when_not_configured():
    assert not telegram.enabled(_settings(telegram_bot_token=""))
    with pytest.raises(telegram.TelegramError, match="not configured"):
        await telegram.send_message(_settings(telegram_chat_id=""), "x")


def test_long_text_is_truncated_to_api_limit():
    assert len(telegram.clip("я" * 5000)) == telegram.MAX_TEXT
