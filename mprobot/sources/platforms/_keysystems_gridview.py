"""Shared engine for Keysystems «РИС малых закупок» portals (GzwSP NoticesJson grid).

Used by sverdlovsk (torgi.egov66.ru) and kurgan (zakupki.45fin.ru). Listing only: guests get no
card, no items, no INN, no documents (the grid links open a login prompt). One POST per search
stem; the body filters by substring over number/name/customer. Status is not filtered by the
server, so rows outside the collecting phase are skipped here. Times are local (UTC+5).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from decimal import Decimal

from mprobot.core.models import LotCandidate, SourceCursor, SourcePage
from mprobot.sources.base import BaseSource, ParsedLots, TransportError
from mprobot.sources.http import RateLimiter, retrying_get_capped, retrying_request_capped
from mprobot.sources.platforms._parsing import BROWSER_UA, YEKT, clean, ru_datetime

WORDS = (
    "лиценз", "неисключительн", "программн", "Kaspersky", "Касперск", "КриптоПро", "ViPNet", "1С",
    "антивирус", "Консультант", "Dr.Web", "Astra", "РЕД ОС", "Windows", "Microsoft",
)
ACTIVE_STATUSES = frozenset({"Подача заявок", "Опубликовано"})
MAX_BYTES = 10_000_000
_TOKEN_RE = re.compile(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"')


def notices_body(word: str | None, rows: int, page: int = 0) -> dict:
    local = []
    if word:
        local.append({"columntype": "String", "operation": "ColumnsLike", "value": word,
                      "columnsNames": ["number", "name", "uchr_sname"]})
    return {"settings": {"page": page, "rp": rows, "sortField": "pub_date", "sortDir": "desc",
                         "filter": {}, "localFilter": local}}


def extract_token(html: str) -> str:
    m = _TOKEN_RE.search(html)
    if not m:
        raise TransportError("antiforgery token not found on the grid page")
    return m.group(1)


class KeysystemsGridSource(BaseSource):
    """Subclasses set name, BASE (scheme + host), REGION, ROWS and optionally NEEDS_TOKEN."""

    name = "keysystems_gridview"  # placeholder, every portal subclass overrides it
    BASE: str
    REGION: str
    ROWS: int = 100
    NEEDS_TOKEN: bool = False

    def __init__(self, client, words: tuple[str, ...] = WORDS, limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.words = words
        self.limiter = limiter or RateLimiter(0.4)

    @property
    def notices_url(self) -> str:
        return f"{self.BASE}/smallpurchases/GzwSP/NoticesJson"

    @property
    def grid_url(self) -> str:
        return f"{self.BASE}/smallpurchases/GzwSP/NoticesGrid?ItemId=16&show_title=on&expanded=0"

    async def _headers(self) -> dict:
        headers = {"User-Agent": BROWSER_UA, "Content-Type": "application/json"}
        if self.NEEDS_TOKEN:
            # the GET sets the antiforgery cookie in the client's jar and the page carries the token
            page = await retrying_get_capped(self.client, self.grid_url, max_bytes=MAX_BYTES, limiter=self.limiter,
                                             headers={"User-Agent": BROWSER_UA})
            headers["RequestVerificationToken"] = extract_token(page.decode("utf-8", "replace"))
        return headers

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        headers = await self._headers()
        for index, word in enumerate(self.words):
            body = await retrying_request_capped(
                self.client, "POST", self.notices_url, max_bytes=MAX_BYTES, limiter=self.limiter,
                json=notices_body(word, self.ROWS), headers=headers, retry_statuses=frozenset(),
            )
            yield SourcePage(payload=body, page_number=index + 1, next_cursor={"word": index}, url=self.notices_url)

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(json.loads(page.payload).get("items") or [], self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        if row.get("status") not in ACTIVE_STATUSES:
            return None
        summa = row.get("summa")
        per_unit = str(row.get("wt_edizm") or "") == "1"  # price per unit of goods, not the contract total
        nmc = Decimal(summa) if summa and not per_unit and Decimal(summa) > 0 else None
        deadline_text = row.get("collecting_enddate")
        evidence: dict[str, str] = {}
        if nmc is not None:
            evidence["nmc"] = f"Начальная (максимальная) цена контракта, руб.: {summa}"
        if deadline_text:
            evidence["kp_deadline"] = f"Дата окончания подачи заявок: {deadline_text} (UTC+5)"
        reestr = clean(row.get("reestr_type"))
        return LotCandidate(
            platform=self.name,
            external_id=row["number"],
            # guests have no per-lot page: the URL opens the portal grid, the fragment names the lot
            url=f"{self.BASE}/smallpurchases/#{row['number']}",
            title=clean(row.get("name")) or row["number"],
            customer_name=clean(row.get("uchr_sname")),
            region=self.REGION,
            nmc=nmc,
            currency="RUB" if nmc is not None else None,
            published_at=ru_datetime(row.get("pub_date"), YEKT),
            kp_deadline=ru_datetime(deadline_text, YEKT),
            procedure_type=f"Малая закупка ({reestr}-ФЗ)" if reestr else "Малая закупка",
            raw=row,
            evidence=evidence,
        )
