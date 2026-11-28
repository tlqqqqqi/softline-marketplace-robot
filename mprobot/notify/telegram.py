"""Telegram Bot API sendMessage / sendMediaGroup over httpx (through EGRESS_PROXY_URL when set). Off when not
configured.

The request URL carries the bot token: errors carry only the exception type, HTTP status and the API's numeric
error code, and the worker silences httpx/httpcore request logging (`mprobot.worker.quiet_http_loggers`).
"""

from __future__ import annotations

import html as html_lib
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

import httpx

from mprobot.config import Settings
from mprobot.sources.http import normalize_egress_proxy_url

API_BASE = "https://api.telegram.org"
MAX_TEXT = 4096
MAX_CAPTION = 1024
MAX_GROUP = 10
TIMEOUT_SECONDS = 15.0
FILES_TIMEOUT_SECONDS = 60.0


class FileLike(Protocol):
    filename: str
    content: bytes
    mime: str


class TelegramError(Exception):
    pass


def enabled(settings: Settings) -> bool:
    return settings.telegram_enabled


def clip(text: str, limit: int = MAX_TEXT) -> str:
    """Plain text only: an HTML string is never cut (callers build HTML to fit, see `stage.render`)."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def plain(html_text: str) -> str:
    """Telegram HTML -> the visible text (tags dropped, entities decoded)."""
    return html_lib.unescape(re.sub(r"<[^>]*>", "", html_text))


def _url(settings: Settings, method: str) -> str:
    if not enabled(settings):
        raise TelegramError("telegram is not configured (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
    return f"{API_BASE}/bot{settings.telegram_bot_token.get_secret_value()}/{method}"


async def send_message(settings: Settings, text: str, *, html: bool = False,
                       client: httpx.AsyncClient | None = None) -> int:
    """Send `text` to TELEGRAM_CHAT_ID (`html`: Telegram HTML markup, the caller escapes the data); returns the
    message id. Raises TelegramError on any failure."""
    url = _url(settings, "sendMessage")
    if html and len(text) > MAX_TEXT:  # never cut serialized HTML: send the visible text instead
        text, html = plain(text), False
    payload = {"chat_id": settings.telegram_chat_id, "text": clip(text), "disable_web_page_preview": True}
    if html:
        payload["parse_mode"] = "HTML"
    return await _post(settings, url, client, json=payload)


async def send_with_files(settings: Settings, html_text: str, files: Sequence[FileLike], *,
                          client: httpx.AsyncClient | None = None, text_sent: int | None = None,
                          on_text: Callable[[int], Awaitable[None]] | None = None) -> int:
    """One block in the chat: the files as a document album with `html_text` as the caption of the last one (one file
    -> sendDocument, an album needs 2..10). No files -> a plain HTML message; a caption over the Telegram limit -> the
    message, then the files.
    A retry after the separate text went out but the upload failed: pass `text_sent` (that message id) and the text is
    not sent again (no files now on such a retry -> TelegramError, a failed attempt); `on_text(message_id)` is
    awaited right after the text is sent, so the caller can record it.
    Returns the id of the first message sent."""
    files = list(files)[:MAX_GROUP]
    if not files and text_sent is not None:  # the text is out, its files are gone now: never resend, retry later
        raise TelegramError("files unavailable for the retry")
    if not files:
        return await send_message(settings, html_text, html=True, client=client)
    first = None
    caption = html_text
    if len(html_text) > MAX_CAPTION:
        if text_sent is not None:
            first = text_sent
        else:
            first = await send_message(settings, html_text, html=True, client=client)
            if on_text is not None:
                await on_text(first)
        caption = ""
    if len(files) == 1:
        f = files[0]
        data = {"chat_id": settings.telegram_chat_id}
        if caption:
            data |= {"caption": caption, "parse_mode": "HTML"}
        mid = await _post(settings, _url(settings, "sendDocument"), client, data=data,
                          files={"document": (f.filename, f.content, f.mime)}, timeout=FILES_TIMEOUT_SECONDS)
        return first if first is not None else mid
    url = _url(settings, "sendMediaGroup")
    media = []
    for i in range(len(files)):
        item = {"type": "document", "media": f"attach://f{i}"}
        if caption and i == len(files) - 1:
            item |= {"caption": caption, "parse_mode": "HTML"}
        media.append(item)
    upload = {f"f{i}": (f.filename, f.content, f.mime) for i, f in enumerate(files)}
    mid = await _post(settings, url, client, data={"chat_id": settings.telegram_chat_id, "media": json.dumps(media)},
                      files=upload, timeout=FILES_TIMEOUT_SECONDS)
    return first if first is not None else mid


async def _post(settings: Settings, url: str, client: httpx.AsyncClient | None, *, timeout: float = TIMEOUT_SECONDS,
                **kw) -> int:
    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=timeout, proxy=normalize_egress_proxy_url(settings.egress_proxy_url))
    try:
        resp = await client.post(url, **kw)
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
    if isinstance(result, list):  # sendMediaGroup: the album's messages
        result = result[0] if result else None
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        # the response body is never echoed: it may carry anything
        raise TelegramError("malformed response: no integer message_id")
    return message_id


_BOT_NAME: dict[str, str] = {}


async def bot_username(settings: Settings) -> str:
    """The bot's @username from getMe, cached per token for the process; "" when not configured or unreachable."""
    token = settings.telegram_bot_token.get_secret_value()
    if not token:
        return ""
    if token in _BOT_NAME:
        return _BOT_NAME[token]
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS,
                                     proxy=normalize_egress_proxy_url(settings.egress_proxy_url)) as client:
            resp = await client.get(f"{API_BASE}/bot{token}/getMe")
        name = (resp.json().get("result") or {}).get("username") or ""
    except (httpx.HTTPError, ValueError, AttributeError):
        return ""  # never echo the URL: it carries the token
    if name:
        _BOT_NAME[token] = name
    return name
