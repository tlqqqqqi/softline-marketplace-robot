"""Normalisation and bounded cleanup for untrusted text that goes into prompts."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_SPACE_RUN_RE = re.compile(r" {2,}")
_NEWLINE_RUN_RE = re.compile(r"\n{3,}")


def sanitize_text(raw: str, *, max_chars: int) -> str:
    """NFC-normalise, drop control/format characters (bidi overrides, NUL), squeeze runs, cap."""
    if max_chars < 0:
        raise ValueError("max_chars must be non-negative")
    normalized = unicodedata.normalize("NFC", raw)
    cleaned = "".join(
        ch for ch in normalized if ch in {"\n", "\t"} or unicodedata.category(ch) not in {"Cc", "Cf"}
    )
    cleaned = _SPACE_RUN_RE.sub(" ", cleaned)
    cleaned = _NEWLINE_RUN_RE.sub("\n\n", cleaned)
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars == 0:
        return ""
    return f"{cleaned[: max_chars - 1]}…"


def sanitize_tree(value: Any, *, max_chars: int) -> Any:
    """sanitize_text applied to every string inside nested dicts/lists (e.g. a lot JSON)."""
    if isinstance(value, str):
        return sanitize_text(value, max_chars=max_chars)
    if isinstance(value, dict):
        return {k: sanitize_tree(v, max_chars=max_chars) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_tree(v, max_chars=max_chars) for v in value]
    return value
