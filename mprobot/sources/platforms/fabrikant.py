"""Фабрикант (fabrikant.ru): Next.js server action `fetchTrades`, lots without an ЕИС number only.

The feed has no REST API. `POST /procedure/search/purchases` with header `Next-Action: <id>` and
body `["purchases", {...filters}]` returns a flight stream whose `1:` line is
`{"success": {"count_all", "items": [...]}}`.

The action id is a build hash that changes on every platform deploy, so it is re-read from the live
page bundle on each run, the way the browser learns it:

1. GET the search page with `RSC: 1` -> flight stream with a row
   `I[<module>,["$2","$3",...],"TradeListMore"]`. Since 2026-11 the chunk list holds `$x`
   references to rows `x:"/procedure/search/_next/static/chunks/<hash>.js"` (the old client matched
   literal paths only and found nothing); both forms are accepted.
2. Fetch the module's chunks newest-last first, match `("<hex>", ... "fetchTrades")`.
3. A 404 on the POST (stale id after their deploy mid-run) triggers one re-discovery.

All sections are queried (commercial, Rosatom, Маркет); lots carrying `purchase_oos_number` are
44/223-ФЗ duplicates of ЕИС and are dropped. Dates are naive Moscow time. INN, items and documents
are only on the card (not fetched here: the listing is enough for the prefilter, yield is ~1 lot).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from decimal import Decimal

from tenacity.wait import wait_base

from mprobot.core.models import LotCandidate, ProbeResult, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor, TransportError
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_get_capped, retrying_request_capped
from mprobot.sources.platforms._shared import (
    MSK,
    after_page,
    budget_spent,
    clean,
    money,
    next_word,
    start_of,
    usable_queries,
)

SEARCH_URL = "https://www.fabrikant.ru/procedure/search/purchases"
DISCOVERY_URL = SEARCH_URL + "?section_ids%5B%5D=2&_rsc"
CHUNK_BASE = "https://www.fabrikant.ru/procedure/search/_next/"
MAX_BYTES = 8_000_000
MAX_CHUNKS = 12
PAGE_LIMIT = 100
LIVE_STATUSES = ("1", "5")  # 1 = приём заявок, 5 = ожидается начало приёма
_DT_FORMAT = "%Y-%m-%d %H:%M:%S"

_MODULE_ROW_RE = re.compile(r"I\[\d+,\[(?P<chunks>[^\n]*?)\],\"TradeListMore\"\]")
_REF_RE = re.compile(r"\"\$([0-9a-f]+)\"")
_LITERAL_RE = re.compile(r"\"(?:/procedure/search/_next/)?(static/chunks/[^\"]+\.js)\"")
_ROW_PATH_RE = re.compile(r"^([0-9a-f]+):\"(?:/procedure/search/_next/)?(static/chunks/[^\"]+\.js)\"", re.M)
_ACTION_RE = re.compile(r"\(\"(?P<id>[0-9a-f]{32,64})\"[^;]{0,200}\"fetchTrades\"\)")


class ActionDiscoveryError(TransportError):
    """The server action id could not be read from the current page bundle."""


def trade_list_chunks(page: str) -> list[str]:
    """Chunk paths (relative to CHUNK_BASE) of the TradeListMore module, in page order."""
    row = _MODULE_ROW_RE.search(page)
    if row is None:
        raise ActionDiscoveryError("fabrikant: no TradeListMore module row in the flight stream")
    listed = row.group("chunks")
    paths = dict(_ROW_PATH_RE.findall(page))
    chunks = [paths[ref] for ref in _REF_RE.findall(listed) if ref in paths]
    chunks += _LITERAL_RE.findall(listed)
    if not chunks:
        raise ActionDiscoveryError("fabrikant: TradeListMore row lists no resolvable chunks")
    return chunks


def find_action_id(chunk_js: str) -> str | None:
    m = _ACTION_RE.search(chunk_js)
    return m.group("id") if m else None


def _envelope(payload: bytes) -> dict | None:
    """The `{"success": {...}}` object of the flight stream, or None."""
    for line in payload.decode("utf-8", errors="replace").split("\n"):
        _head, sep, rest = line.partition(":")
        if not sep or not rest.startswith("{") or '"success"' not in rest:
            continue
        try:
            data = json.loads(rest, parse_float=Decimal)
        except ValueError:
            continue
        success = data.get("success") if isinstance(data, dict) else None
        if isinstance(success, dict) and isinstance(success.get("items"), list):
            return success
    return None


def _total_pages(payload: bytes) -> int:
    success = _envelope(payload) or {}
    pages = (success.get("pagination") or {}).get("pages")
    if isinstance(pages, int):
        return pages
    count = success.get("count_all")
    return -(-count // PAGE_LIMIT) if isinstance(count, int) else 1


def _msk(raw: str) -> datetime:
    return datetime.strptime(raw, _DT_FORMAT).replace(tzinfo=MSK)


class FabrikantSource(BaseSource):
    name = "fabrikant"

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None) -> None:
        self.client = client
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait
        self.action_id: str | None = None

    async def _get(self, url: str, **kw) -> str:
        body = await retrying_get_capped(self.client, url, max_bytes=MAX_BYTES, limiter=self.limiter,
                                         wait=self.wait, **kw)
        return body.decode("utf-8", errors="replace")

    async def discover(self) -> str:
        chunks = trade_list_chunks(await self._get(DISCOVERY_URL, headers={"RSC": "1"}))
        probed = []
        for chunk in list(reversed(chunks))[:MAX_CHUNKS]:
            probed.append(chunk)
            try:
                found = find_action_id(await self._get(CHUNK_BASE + chunk))
            except TransportError:
                continue  # a chunk renamed by a deploy between the two requests
            if found:
                self.action_id = found
                return found
        raise ActionDiscoveryError(f"fabrikant: fetchTrades not found in {len(probed)} of {len(chunks)} chunks")

    async def _post(self, query: str, page: int = 1) -> bytes:
        body = ["purchases", {"query": query, "section_ids": [], "statuses": list(LIVE_STATUSES),
                              "page_limit": str(PAGE_LIMIT), "page_number": str(page), "sort_order": "date_publication",
                              "sort_direction": "desc"}]
        return await retrying_request_capped(
            self.client, "POST", SEARCH_URL, max_bytes=MAX_BYTES, limiter=self.limiter, wait=self.wait,
            content=json.dumps(body, ensure_ascii=False).encode(),
            headers={"Next-Action": self.action_id or "", "Content-Type": "text/plain;charset=UTF-8",
                     "Accept": "text/x-component"},
        )

    async def _search(self, query: str, page: int = 1) -> bytes:
        if self.action_id is None:
            await self.discover()
        try:
            return await self._post(query, page)
        except TransportError as exc:
            if "-> 404" not in str(exc):
                raise
            await self.discover()  # stale id: their deploy happened mid-run
            return await self._post(query, page)

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        start, page = start_of(cursor, len(self.queries))
        n = 0
        for index in range(start, len(self.queries)):
            done = 0
            while True:
                payload = await self._search(self.queries[index], page)
                done += 1
                n += 1
                nxt = after_page(index, page, _total_pages(payload))
                yield SourcePage(payload=payload, page_number=n, next_cursor=nxt or next_word(index, len(self.queries)),
                                 url=SEARCH_URL)
                if nxt is None:
                    break
                if budget_spent(done):
                    return  # cap hit mid-word: the cursor keeps this word at its next page
                page = nxt["page"]
            page = 1

    def parse(self, page: SourcePage) -> ParsedLots:
        success = _envelope(page.payload)
        if success is None:
            raise ParseDriftError("fabrikant: no success envelope in the flight stream")
        return self.parse_rows(success["items"], self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        fields = row["fields"]
        if clean(fields.get("purchase_oos_number")) or row.get("procedure_direction") != "buy":
            return None  # ЕИС duplicate or a sale
        status = row.get("status")
        if str(status) not in LIVE_STATUSES:
            return None
        ext = f"{fields['procedure_number']}-{fields['sequence_number']}"
        title = clean(row.get("common_name"))
        if not title:
            raise ValueError(f"lot {ext} has no title")
        customers = [c for c in fields.get("customers") or [] if clean(c.get("firm_name"))]
        organizer = clean((fields.get("organizer") or {}).get("firm_name"))
        nmc = None
        if row.get("converted_currency") == "RUB" and row.get("converted_price") is not None:
            nmc = money(Decimal(str(row["converted_price"])))
        # date_unsealing is the bid opening, not a submission cutoff; the listing has no cutoff field
        unsealing_raw = row.get("date_unsealing")
        published_raw = row.get("date_publication")
        evidence = {}
        if nmc is not None:
            evidence["nmc"] = f"{row['converted_price']} {row['converted_currency']}"
        return LotCandidate(
            platform=self.name,
            external_id=ext,
            url=fields.get("lot_url") or fields["procedure_url"],
            title=title,
            customer_name=clean(customers[0]["firm_name"]) if customers else None,
            nmc=nmc,
            currency="RUB" if nmc is not None else None,
            published_at=_msk(published_raw) if published_raw else None,
            kp_deadline=None,
            procedure_type=clean(fields.get("procedureName")),
            msp_only=row["is_msp"] if isinstance(row.get("is_msp"), bool) else None,
            raw={"section": row.get("section_enum"), "section_name": row.get("section_name"), "status": status,
                 "eis_number": None, "organizer": organizer,
                 "date_unsealing": _msk(unsealing_raw).isoformat() if unsealing_raw else None,
                 "procedure_url": fields.get("procedure_url"),
                 "listing": json.loads(json.dumps(row, default=str))},
            evidence=evidence,
        )

    async def probe(self) -> ProbeResult:
        try:
            action = await self.discover()
            lots = self.parse(SourcePage(payload=await self._post(self.queries[0]), page_number=1))
        except Exception as exc:  # noqa: BLE001 - a health check reports, never raises
            return ProbeResult(ok=False, detail=f"{type(exc).__name__}: {exc}")
        return ProbeResult(ok=True, detail=f"action {action[:8]}..., first word: {len(lots)} lots without ЕИС")


DESCRIPTOR = SourceDescriptor(
    id="fabrikant",
    title="Фабрикант (без номера ЕИС)",
    transport="direct",
    allowlist=frozenset({"www.fabrikant.ru"}),
    factory=lambda settings, client: FabrikantSource(client, limiter=RateLimiter(1.0)),
    notes="Next.js server action id re-read from the page bundle each run; ЕИС duplicates dropped",
)
