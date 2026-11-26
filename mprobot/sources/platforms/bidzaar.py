"""Bidzaar (bidzaar.com): native procedures, anonymous JSON API.

Listing: GET /api/process/light/procedures/available, one page of the newest accepting
(status=1) procedures per search word. Paging params are mandatory: without them the endpoint
hangs. The listing has no price and no items; the card (main-view + positions) adds items with
qty, the buyer's start price when set, payment terms from the description, and the file list.
Files are listed by name and URL only, never downloaded here (robots disallows the download path).
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal

from selectolax.lexbor import LexborHTMLParser

from mprobot.core.models import DocRef, Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor, TransportError
from mprobot.sources.http import RateLimiter, retrying_get_capped
from mprobot.sources.platforms._parsing import BROWSER_UA, clean

BASE = "https://bidzaar.com"
LISTING_URL = f"{BASE}/api/process/light/procedures/available"
CARD_URL = f"{BASE}/api/process/light/procedures/read"
DOWNLOAD_URL = f"{BASE}/api/filestorage/files/download"
LOT_URL = f"{BASE}/app/process/light"

WORDS = (
    "лицензии", "программное обеспечение", "1С", "Kaspersky", "Касперский", "право использования",
    "неисключительных прав", "Microsoft", "Windows", "антивирус", "Astra Linux", "РЕД ОС",
)
PAGE_SIZE = 100
MAX_BYTES = 10_000_000
HEADERS = {"User-Agent": BROWSER_UA, "Accept": "application/json"}


def _iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _description_parts(description_html: str | None) -> tuple[str | None, list[str]]:
    """Plain text of the description and its paragraphs (one per <p>)."""
    if not description_html:
        return None, []
    tree = LexborHTMLParser(description_html)
    paragraphs = [t for p in tree.css("p") if (t := clean(p.text(separator=" ")))]
    return clean(" ".join(paragraphs)) or clean(tree.text(separator=" ")), paragraphs


_PAYMENT_RE = re.compile(r"Условия оплаты\s*:\s*(.+)", re.I)
_CONTRACT_RE = re.compile(r"^(?:\d+\.\s*)?(Договор\b.+)", re.I)


class BidzaarSource(BaseSource):
    name = "bidzaar"
    supports_card = True

    def __init__(self, client, words: tuple[str, ...] = WORDS, limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.words = words
        self.limiter = limiter or RateLimiter(1.0)

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        for index, word in enumerate(self.words):
            params = {
                "paging.page": 1, "paging.size": PAGE_SIZE, "search": word,
                "sorting.key": "publishDate", "sorting.direction": "desc",
                "filters[0].field": "status", "filters[0].operator": "eq", "filters[0].value": 1,
            }
            body = await retrying_get_capped(self.client, LISTING_URL, max_bytes=MAX_BYTES, limiter=self.limiter,
                                             params=params, headers=HEADERS)
            yield SourcePage(payload=body, page_number=index + 1, next_cursor={"word": index}, url=LISTING_URL)

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(json.loads(page.payload).get("items") or [], self._lot)

    def _lot(self, row: dict) -> LotCandidate:
        addresses = row.get("deliveryAddresses") or []
        evidence: dict[str, str] = {}
        if row.get("acceptanceEndDate"):
            evidence["kp_deadline"] = f"acceptanceEndDate: {row['acceptanceEndDate']}"
        return LotCandidate(
            platform=self.name,
            external_id=row["id"],
            url=f"{LOT_URL}/{row['id']}",
            title=row["name"],
            customer_name=clean(row.get("companyName")),
            region=clean(addresses[0].get("region")) if addresses else None,
            published_at=_iso(row.get("publishDate")),
            kp_deadline=_iso(row.get("acceptanceEndDate")),
            raw=row,
            evidence=evidence,
        )

    async def _get_json(self, url: str):
        body = await retrying_get_capped(self.client, url, max_bytes=MAX_BYTES, limiter=self.limiter, headers=HEADERS)
        return json.loads(body)

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        card_url = f"{CARD_URL}/{lot.external_id}/main-view"
        card = await self._get_json(card_url)
        general = card.get("generalInformation") or {}
        params = card.get("parameters") or {}
        version = (card.get("versionInformation") or {}).get("id")
        positions: list[dict] = []
        if version and params.get("positionsEnabled", True):
            try:
                positions = await self._get_json(f"{CARD_URL}/{lot.external_id}/versions/{version}/positions") or []
            except TransportError:
                positions = []  # restricted procedures answer 403: keep the card without items

        items = []
        for pos in positions:
            name = clean(pos.get("name"))
            if not name:
                continue
            start = pos.get("startPrice")
            count = pos.get("count")
            items.append(LotItem(
                name=name,
                qty=Decimal(str(count)) if count is not None else None,
                unit=clean(pos.get("unit")),
                unit_price=Decimal(str(start)) if start else None,
            ))
        evidence = dict(lot.evidence)
        nmc = None
        if items and all(i.unit_price is not None and i.qty is not None for i in items):
            nmc = sum((i.unit_price * i.qty for i in items), Decimal("0"))
            evidence["nmc"] = Evidence("sum of positions[].startPrice * count", source="card", url=card_url)

        text, paragraphs = _description_parts(general.get("description"))
        payment = contract = None
        for para in paragraphs:
            if payment is None and (m := _PAYMENT_RE.search(para)):
                payment = clean(m.group(1))
                evidence["payment_text"] = Evidence(para, source="card", url=card_url)
            elif contract is None and (m := _CONTRACT_RE.match(para)):
                contract = clean(m.group(1))
                evidence["contract_text"] = Evidence(para, source="card", url=card_url)

        docs = [
            DocRef(name=f"{f['name']}.{f['extension']}" if f.get("extension") else f["name"],
                   url=f"{DOWNLOAD_URL}/{f['fileId']}", size_hint=f.get("length"))
            for f in general.get("files") or [] if f.get("fileId") and not f.get("deletedDate")
        ]
        return dataclasses.replace(
            lot,
            items=tuple(items),
            nmc=nmc,
            currency=params.get("currency") or lot.currency,
            kp_deadline=_iso(params.get("acceptanceEndDate")) or lot.kp_deadline,
            payment_text=payment,
            contract_text=contract,
            requirements_text=text,
            docs=tuple(docs),
            raw={**lot.raw, "card": {"parameters": params, "tags": card.get("tags"), "positions": positions}},
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="bidzaar",
    title="Bidzaar",
    transport="direct",
    allowlist=frozenset({"bidzaar.com"}),
    factory=lambda settings, client: BidzaarSource(client),
    notes="JSON listing per search word (status=1), card main-view + positions; files listed, not downloaded",
)
