"""Shared engine for Keysystems «РИС малых закупок» portals (GzwSP NoticesJson grid).

Used by sverdlovsk (torgi.egov66.ru) and kurgan (zakupki.45fin.ru). Listing only: guests get no
card, no items, no INN, no documents (the grid links open a login prompt). One POST per search
stem and page (0-based `settings.page`, `totalRows` in the answer); the body filters by substring
over number/name/customer. Status is not filtered by the server and rows come newest first, so a
word is followed for at most MAX_PAGES_PER_WORD pages: deeper rows are closed procedures. The
cursor {i, page} (page 1-based) names the next request; a completed scan resets it. Rows outside
the collecting phase are skipped here. Times are local (UTC+5); a date-only deadline is unknown.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from decimal import Decimal

from mprobot.core.models import LotCandidate, SourceCursor, SourcePage
from mprobot.sources.base import BaseSource, ParsedLots, RateLimitError, TransportError
from mprobot.sources.http import RateLimiter, retrying_get_capped, retrying_request_capped
from mprobot.sources.platforms._parsing import BROWSER_UA, YEKT, clean, ru_datetime
from mprobot.sources.platforms._shared import MAX_PAGES_PER_WORD, next_word, start_of

WORDS = (
    "лиценз", "неисключительн", "программн", "Kaspersky", "Касперск", "КриптоПро", "ViPNet", "1С",
    "антивирус", "Консультант", "Dr.Web", "Astra", "РЕД ОС", "Windows", "Microsoft",
)
ACTIVE_STATUSES = frozenset({"Подача заявок", "Опубликовано"})
MAX_BYTES = 10_000_000
# both portals answer 429 to a brisk scan: one request per 3 s, and a 429 waits 10/30/60 s before
# the next try; a fourth 429 ends the run (pages already yielded are kept, the run is partial)
REQUEST_RATE = 1 / 3
BACKOFF_429 = (10.0, 30.0, 60.0)
_TOKEN_RE = re.compile(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"')


def notices_body(word: str | None, rows: int, page: int = 0) -> dict:
    local = []
    if word:
        local.append({"columntype": "String", "operation": "ColumnsLike", "value": word,
                      "columnsNames": ["number", "name", "uchr_sname"]})
    return {"settings": {"page": page, "rp": rows, "sortField": "pub_date", "sortDir": "desc",
                         "filter": {}, "localFilter": local}}


def has_more(payload: bytes, page: int, rows: int) -> bool:
    """True when 0-based `page` was full and the answer says more rows follow."""
    try:
        data = json.loads(payload)
    except ValueError:
        return False  # parse() reports the drift
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return False
    total = data.get("totalRows")
    if isinstance(total, int):
        return (page + 1) * rows < total
    return len(items) >= rows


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

    def __init__(self, client, words: tuple[str, ...] = WORDS, limiter: RateLimiter | None = None,
                 max_pages: int = MAX_PAGES_PER_WORD, backoff: tuple[float, ...] = BACKOFF_429,
                 sleep=asyncio.sleep) -> None:
        self.client = client
        self.words = words
        self.limiter = limiter or RateLimiter(REQUEST_RATE)
        self.max_pages = max_pages
        self.backoff = backoff
        self._sleep = sleep

    async def _polite(self, call):
        """Run `call()`; on 429 wait out each BACKOFF step and retry, re-raising after the last."""
        for delay in (*self.backoff, None):
            try:
                return await call()
            except RateLimitError:
                if delay is None:
                    raise
                await self._sleep(delay)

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
            page = await self._polite(lambda: retrying_get_capped(
                self.client, self.grid_url, max_bytes=MAX_BYTES, limiter=self.limiter,
                headers={"User-Agent": BROWSER_UA}))
            headers["RequestVerificationToken"] = extract_token(page.decode("utf-8", "replace"))
        return headers

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        start, page = start_of(cursor, len(self.words))
        headers = await self._headers()
        number = 0
        for index in range(start, len(self.words)):
            while True:
                request = notices_body(self.words[index], self.ROWS, page - 1)
                body = await self._polite(lambda: retrying_request_capped(
                    self.client, "POST", self.notices_url, max_bytes=MAX_BYTES, limiter=self.limiter,
                    json=request, headers=headers, retry_statuses=frozenset(),  # noqa: B023 - awaited at once
                ))
                number += 1
                more = page < self.max_pages and has_more(body, page - 1, self.ROWS)
                nxt = {"i": index, "page": page + 1} if more else next_word(index, len(self.words))
                yield SourcePage(payload=body, page_number=number, next_cursor=nxt, url=self.notices_url)
                if not more:
                    break
                page += 1
            page = 1

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(json.loads(page.payload).get("items") or [], self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        if row.get("status") not in ACTIVE_STATUSES:
            return None
        summa = row.get("summa")
        per_unit = str(row.get("wt_edizm") or "") == "1"  # price per unit of goods, not the contract total
        nmc = Decimal(summa) if summa and not per_unit and Decimal(summa) > 0 else None
        deadline_text = row.get("collecting_enddate")
        deadline = ru_datetime(deadline_text, YEKT, require_time=True)  # date-only: unknown, raw keeps it
        evidence: dict[str, str] = {}
        if nmc is not None:
            evidence["nmc"] = f"Начальная (максимальная) цена контракта, руб.: {summa}"
        if deadline is not None:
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
            kp_deadline=deadline,
            procedure_type=f"Малая закупка ({reestr}-ФЗ)" if reestr else "Малая закупка",
            raw=row,
            evidence=evidence,
        )
