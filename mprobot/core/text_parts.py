"""Joined card fields without repeats: a platform lists the same address or organisation for every delivery
point («г Калининград, пл Гуськова, д 1 | г Калининград, пл Гуськова, д 1»).

`join_unique` is used where a source builds such a field; `dedupe_parts` cleans a stored value at display time,
so rows collected before the fix render clean too. Parts compare case-, space- and trailing-punctuation-insensitively;
the first spelling wins.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_SPLIT = re.compile(r"(\s+\|\s+|;\s+)")
_WS = re.compile(r"\s+")


def _key(part: str) -> str:
    return _WS.sub(" ", part.casefold().replace("ё", "е")).strip(" .,;|")


def join_unique(parts: Iterable[str | None], sep: str) -> str | None:
    """Non-empty parts joined by `sep`, each distinct part once; None when nothing is left."""
    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        text = (part or "").strip()
        key = _key(text)
        if key and key not in seen:
            seen.add(key)
            out.append(text)
    return sep.join(out) or None


def dedupe_parts(text: str | None) -> str | None:
    """`text` with repeated « | » / «; » parts removed (separators kept as they were before each kept part)."""
    if not text:
        return text
    pieces = _SPLIT.split(text)
    seen: set[str] = set()
    out: list[str] = []
    for i in range(0, len(pieces), 2):
        part = pieces[i].strip()
        key = _key(part)
        if not key or key in seen:
            continue
        seen.add(key)
        if out:
            out.append(pieces[i - 1] if i else "; ")
        out.append(part)
    return "".join(out)
