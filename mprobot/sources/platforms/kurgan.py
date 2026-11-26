"""Курганская обл.: РИС малых закупок zakupki.45fin.ru (Keysystems grid, listing only).

Same engine as Sverdlovsk plus an antiforgery bootstrap: GET the grid page (sets the cookie),
send its __RequestVerificationToken as a header on the JSON POST. The portal pins 30 rows.
"""

from __future__ import annotations

from mprobot.sources.base import SourceDescriptor
from mprobot.sources.platforms._keysystems_gridview import KeysystemsGridSource


class KurganSource(KeysystemsGridSource):
    name = "kurgan"
    BASE = "https://zakupki.45fin.ru"
    REGION = "Курганская область"
    ROWS = 30
    NEEDS_TOKEN = True


DESCRIPTOR = SourceDescriptor(
    id="kurgan",
    title="Курганская обл. — малые закупки (zakupki.45fin.ru)",
    transport="ru",
    allowlist=frozenset({"zakupki.45fin.ru"}),
    factory=lambda settings, client: KurganSource(client),
    notes="listing only (card needs ЭЦП login); CSRF bootstrap; low volume",
)
