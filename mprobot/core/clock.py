"""The rule clock of a lot: wall time, except for a retro lot (a past purchase replayed by `mprobot.retro`), which
keeps the clock of its replay in raw.retro_clock so every rule (H5 in the document gate, the КП deadline, the КП
issue date and validity) judges it as a real-time run would have then."""

from __future__ import annotations

from datetime import datetime
from typing import Any


def lot_clock(lot: Any, now: datetime) -> datetime:
    raw = getattr(lot, "raw", None)
    raw = raw if isinstance(raw, dict) else {}
    if raw.get("retro") and isinstance(raw.get("retro_clock"), str):
        try:
            return datetime.fromisoformat(raw["retro_clock"])
        except ValueError:
            return now
    return now
