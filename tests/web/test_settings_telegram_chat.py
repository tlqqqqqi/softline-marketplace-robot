"""The Telegram chat id is editable in Settings and wins over env TELEGRAM_CHAT_ID."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mprobot.config import Settings
from mprobot.notify import prefs
from mprobot.web import runtime_settings
from mprobot.web.schemas import SettingsIn


def _cfg(**kw) -> Settings:
    return Settings(_env_file=None, **({"telegram_bot_token": "123:abc", "telegram_chat_id": "-100500"} | kw))


async def test_saved_chat_id_wins_over_env_and_empty_falls_back(session_factory):
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn(telegram_chat_id="-1001234567890"))
    async with session_factory() as s:
        assert (await prefs.with_chat(s, _cfg())).telegram_chat_id == "-1001234567890"
        out = await runtime_settings.load(s, _cfg())
        assert out.telegram_chat_id == "-1001234567890" and out.telegram_configured
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn(telegram_chat_id=""))
    async with session_factory() as s:
        assert (await prefs.with_chat(s, _cfg())).telegram_chat_id == "-100500"


@pytest.mark.parametrize("bad", ["abc", "12", "-100 500", "@a", "https://t.me/x"])
def test_chat_id_validation(bad):
    with pytest.raises(ValidationError):
        SettingsIn(telegram_chat_id=bad)


@pytest.mark.parametrize("good", ["-1001234567890", "123456789", "@softline_deals"])
def test_chat_id_accepts_ids_and_channel_names(good):
    assert SettingsIn(telegram_chat_id=f" {good} ").telegram_chat_id == good
