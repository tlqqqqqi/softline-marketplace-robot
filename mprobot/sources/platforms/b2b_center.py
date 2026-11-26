"""B2B-Center - guest market search (www.b2b-center.ru).

Listing-only: GET /site/api/v1/market-search/?query=<word>&tab=actual returns ONE page of at most
20 rows to a guest (page, sort and date filters are ignored), so coverage comes from one request
per query word in `core.queries`. Rows are kept when tagged «ПО (программное обеспечение)»
(tag id 640) or when the title names software. Documents need a registered account, so `docs`
stays empty and the evidence says so; items are not in the listing (only a positions count).
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from mprobot.core.models import Evidence, LotCandidate, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES, text_mentions_software
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_request_capped

SITE = "https://www.b2b-center.ru"
LISTING_URL = f"{SITE}/site/api/v1/market-search/"
SOFTWARE_TAG_ID = 640
MAX_BYTES = 5 * 1024 * 1024
MSK = timezone(timedelta(hours=3))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36",
    "Accept": "application/json",
}
DOCS_NOTE = "Документация от организатора доступна только зарегистрированным пользователям"


def _text(value: str | None) -> str:
    """Strip tags (<mark>, <span>) and entities, collapse whitespace."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", value or ""))
    return re.sub(r"\s+", " ", plain.replace(" ", " ")).strip()


def _price(value: str | None) -> Decimal | None:
    """«341 600,00&nbsp;<span>₽</span>» -> 341600.00; «Без указания цены» -> None."""
    text = _text(value)
    if not re.search(r"\d", text):
        return None
    try:
        return Decimal(re.sub(r"[^\d,.]", "", text).replace(",", "."))
    except InvalidOperation:
        return None


def _msk(value: str | None) -> datetime | None:
    """«02.12.2026 12:00» (site time, MSK) -> aware datetime."""
    if not value:
        return None
    return datetime.strptime(value.strip(), "%d.%m.%Y %H:%M").replace(tzinfo=MSK)


def procedure_type(row: dict) -> str | None:
    """Only an explicit boolean `is_simple_purchase` names the procedure; anything else is unknown."""
    flag = row.get("is_simple_purchase")
    if flag is True:
        return "Простая закупка"
    if flag is False:
        return "Торговая процедура"
    return None


class B2bCenterSource(BaseSource):
    name = "b2b_center"

    def __init__(self, client: SourceHttpClient | None, queries: tuple[str, ...] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.queries = queries
        self.limiter = limiter or RateLimiter(1.0)

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        """One page per query word. Cursor {"q": next query index}; restarts after the last."""
        if self.client is None:
            raise RuntimeError("b2b_center: no HTTP client")
        qi = int(cursor.get("q", 0))
        if qi >= len(self.queries):
            qi = 0
        for number, i in enumerate(range(qi, len(self.queries)), start=1):
            payload = await retrying_request_capped(
                self.client, "GET", LISTING_URL, max_bytes=MAX_BYTES, limiter=self.limiter, headers=HEADERS,
                params={"query": self.queries[i], "tab": "actual"},
            )
            yield SourcePage(payload=payload, page_number=number, next_cursor={"q": i + 1},
                             url=f"{LISTING_URL}?query={self.queries[i]}&tab=actual")

    def parse(self, page: SourcePage) -> ParsedLots:
        data = json.loads(page.payload)
        return self.parse_rows(data.get("trades") or [], self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        title = _text(row["description"])
        tag_ids = {t.get("id") for t in row.get("tags_list") or []}
        if SOFTWARE_TAG_ID not in tag_ids and not text_mentions_software(title):
            return None
        nmc = _price(row.get("price"))
        path = (row.get("url") or "").split("#", 1)[0] or f"/market/tender-{row['trade_id']}/"
        evidence: dict[str, Evidence] = {
            "title": Evidence(quote=title),
            "kp_deadline": Evidence(quote=f"date_actual: {row.get('date_actual')}"),
            "nmc": Evidence(quote=f"price: {_text(row.get('price'))}"),
            "docs": Evidence(quote=DOCS_NOTE),
        }
        kind = procedure_type(row)
        if kind is not None:
            evidence["procedure_type"] = Evidence(quote=f"is_simple_purchase: {row['is_simple_purchase']}")
        customer = _text(row.get("org_name_short")) or None
        if customer:
            evidence["customer_name"] = Evidence(quote=f"org_name_short: {row['org_name_short']}")
        region = _text(row.get("region")) or None
        if region:
            evidence["region"] = Evidence(quote=f"region: {row['region']}")
        volume = row.get("volume") or {}
        if volume.get("count"):
            evidence["items"] = Evidence(quote=f"{volume.get('type') or 'Позиции'}: {volume['count']}")
        return LotCandidate(
            platform=self.name,
            external_id=str(row["trade_id"]),
            url=SITE + path,
            title=title,
            customer_name=customer,
            region=region,
            nmc=nmc,
            nmc_with_vat=None,
            currency="RUB" if nmc is not None and "₽" in (row.get("price") or "") else None,
            published_at=_msk(row.get("date_published")),
            kp_deadline=_msk(row.get("date_actual")),
            procedure_type=kind,
            msp_only=None,
            raw=row,
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="b2b_center",
    title="B2B-Center (market search)",
    transport="direct",
    allowlist=frozenset({"www.b2b-center.ru"}),
    factory=lambda settings, client: B2bCenterSource(client),
    schedule_minutes=120,
    notes="guest search: 20 rows per query word; docs need registration (listing-only)",
    extra={"software_tag_id": SOFTWARE_TAG_ID},
)
