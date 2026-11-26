"""Свердловская обл.: РИС малых закупок torgi.egov66.ru (Keysystems grid, listing only).

No CSRF. The WAF answers 429 after ~16 quick POSTs, so the limiter is slow (0.4 req/s).
"""

from __future__ import annotations

from mprobot.sources.base import SourceDescriptor
from mprobot.sources.platforms._keysystems_gridview import KeysystemsGridSource


class SverdlovskSource(KeysystemsGridSource):
    name = "sverdlovsk"
    BASE = "https://torgi.egov66.ru"
    REGION = "Свердловская область"
    ROWS = 100


DESCRIPTOR = SourceDescriptor(
    id="sverdlovsk",
    title="Свердловская обл. — малые закупки (torgi.egov66.ru)",
    transport="ru",
    allowlist=frozenset({"torgi.egov66.ru"}),
    factory=lambda settings, client: SverdlovskSource(client),
    notes="listing only (card needs ЭЦП login); status filtered client-side",
)
