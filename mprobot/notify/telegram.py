"""Telegram Bot API sendMessage over httpx (through EGRESS_PROXY_URL when set). Off when not configured.

The request URL carries the bot token: errors carry only the exception type, HTTP status and the API's numeric
error code, and the worker silences httpx/httpcore request logging (`mprobot.worker.quiet_http_loggers`).
"""

from __future__ import annotations

import httpx

from mprobot.config import Settings
from mprobot.sources.http import normalize_egress_proxy_url

API_BASE = "https://api.telegram.org"
MAX_TEXT = 4096
TIMEOUT_SECONDS = 15.0


class TelegramError(Exception):
    pass


def enabled(settings: Settings) -> bool:
    return settings.telegram_enabled


def clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


async def send_message(settings: Settings, text: str, *, client: httpx.AsyncClient | None = None) -> int:
    """Send `text` to TELEGRAM_CHAT_ID; returns the message id. Raises TelegramError on any failure."""
    if not enabled(settings):
        raise TelegramError("telegram is not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
    url = f"{API_BASE}/bot{settings.telegram_bot_token.get_secret_value()}/sendMessage"
    payload = {"chat_id": settings.telegram_chat_id, "text": clip(text), "disable_web_page_preview": True}
    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS, proxy=normalize_egress_proxy_url(settings.egress_proxy_url))
    try:
        resp = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        # never echo the URL: it carries the bot token
        raise TelegramError(f"{type(exc).__name__}") from None
    finally:
        if own:
            await client.aclose()
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if resp.status_code != 200 or not data.get("ok"):
        # status and numeric error code only: the API's description text is never logged or stored
        code = data.get("error_code")
        raise TelegramError(f"HTTP {resp.status_code}" + (f", error_code {int(code)}" if isinstance(code, int) else ""))
    result = data.get("result")
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        # the response body is never echoed: it may carry anything
        raise TelegramError("malformed response: no integer message_id")
    return message_id
