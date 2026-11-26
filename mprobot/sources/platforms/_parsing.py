"""Small text helpers shared by the HTML/JSON platform plugins (underscore = not a platform)."""

from __future__ import annotations

import html
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
YEKT = ZoneInfo("Asia/Yekaterinburg")  # UTC+5: Chelyabinsk, Sverdlovsk, Kurgan

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

_SPACE_RE = re.compile(r"\s+")


def clean(text: str | None) -> str | None:
    """Collapse whitespace, unescape entities; empty -> None."""
    if text is None:
        return None
    text = _SPACE_RE.sub(" ", html.unescape(text).replace("\xa0", " ")).strip()
    return text or None


def ru_money(text: str | None) -> Decimal | None:
    """'1 234 567,89 ₽' / '20000.00' -> Decimal; no digits or zero -> None (not set)."""
    if not text:
        return None
    raw = re.sub(r"[^\d,.]", "", text.replace("\xa0", ""))
    if not raw or not re.search(r"\d", raw):
        return None
    raw = raw.replace(",", ".")
    if raw.count(".") > 1:
        head, _, tail = raw.rpartition(".")
        raw = head.replace(".", "") + "." + tail
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return value if value > 0 else None


def ru_qty(text: str | None) -> Decimal | None:
    if not text:
        return None
    raw = re.sub(r"[^\d,.]", "", text).replace(",", ".")
    try:
        return Decimal(raw) if raw else None
    except InvalidOperation:
        return None


_DT_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{2,4})(?:\D+(\d{1,2}):(\d{2}))?")


def ru_datetime(text: str | None, tz: ZoneInfo, *, require_time: bool = False) -> datetime | None:
    """'30.11.2026 08:30', '04.12.26 08:00', '11.02.2026 в 13:09', '22.10.2026' -> aware datetime.

    A date without a time becomes 00:00 local, fine for a publication date. Deadlines pass
    `require_time=True`: a date-only cutoff is unknown (None), never an invented midnight.
    """
    if not text:
        return None
    m = _DT_RE.search(text)
    if not m:
        return None
    day, month, year, hour, minute = m.groups()
    if require_time and hour is None:
        return None
    year_i = int(year) + (2000 if len(year) == 2 else 0)
    return datetime(year_i, int(month), int(day), int(hour or 0), int(minute or 0), tzinfo=tz)
