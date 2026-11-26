"""Small helpers shared by this lane's plugins (not a plugin: the registry skips `_` modules)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

MSK = timezone(timedelta(hours=3))
MONEY_MAX = Decimal(10) ** 12  # numeric(14,2)
_SIZE_RE = re.compile(r"^\s*([\d.,]+)\s*(B|KB|MB|GB)\s*$", re.IGNORECASE)
_UNITS = {"b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3}


def usable_queries(queries: Iterable[str], min_chars: int = 3) -> tuple[str, ...]:
    """Platforms ignore words shorter than three characters (they return the whole feed)."""
    return tuple(q for q in queries if len(q.replace(" ", "")) >= min_chars)


def aware(raw: str, field: str) -> datetime:
    """ISO string with an offset -> aware datetime; a naive one is format drift, not a guess."""
    parsed = datetime.fromisoformat(raw)
    if parsed.utcoffset() is None:
        raise ValueError(f"{field} has no timezone offset: {raw!r}")
    return parsed


def money(value: Decimal) -> Decimal | None:
    """Positive amount within numeric(14,2); zero means hidden (None)."""
    if value == 0:
        return None
    if value < 0 or value >= MONEY_MAX:
        raise ValueError(f"amount out of range: {value}")
    return value


def size_hint(raw: object) -> int | None:
    """'14.495 KB' -> bytes; anything else -> None."""
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, str):
        return None
    m = _SIZE_RE.match(raw)
    if not m:
        return None
    return round(Decimal(m.group(1).replace(",", ".")) * _UNITS[m.group(2).lower()])


def clean(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text or None


MAX_PAGES_PER_WORD = 5


def start_of(cursor: object, n_queries: int) -> tuple[int, int]:
    """Cursor {i, page} -> (keyword index, result page); anything out of range restarts the cycle."""
    cur = cursor if isinstance(cursor, dict) else {}
    i, page = int(cur.get("i", 0)), int(cur.get("page", 1))
    if not 0 <= i < n_queries:
        return 0, 1
    return i, max(page, 1)


def after_page(i: int, page: int, total_pages: int) -> dict[str, int] | None:
    """Cursor after fetching `page` of word `i`; None = word exhausted (advance with next_word)."""
    return {"i": i, "page": page + 1} if page < total_pages else None


def budget_spent(done: int, budget: int = MAX_PAGES_PER_WORD) -> bool:
    """True once `done` pages of the current word were fetched this run: end the run, resume next time."""
    return done >= budget


def next_word(i: int, n_queries: int) -> dict[str, int]:
    return {"i": i + 1, "page": 1} if i + 1 < n_queries else {"i": 0, "page": 1}


def allowed_url(raw: object, base: str, allowlist: Iterable[str]) -> str | None:
    """Resolve against `base`; keep only https URLs whose exact host is allowlisted."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    url = urljoin(base, raw.strip())
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in set(allowlist):
        return None
    return url
