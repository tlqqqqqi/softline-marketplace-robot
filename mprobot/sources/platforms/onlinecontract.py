"""onlinecontract (onlinecontract.ru, API api.onlc.ru): open JSON, listing plus positions.

Listing: `GET /purchases/v1/public/procedures?filters[search]=<word>&filters[status]=1
&include=owner&limit=100&offset=<n>&sort=-firstPublicationTender`, offset pages up to `meta.total`,
at most five pages per word per run; the cursor is {i: word, page: result page}.
`filters[search]` matches the name and the positions text.

What the platform gives: customer (owner), НМЦ (`startPrice` with VAT, `clearStartPrice` without,
0 = hidden), payment terms, the trading session date `date` (offers are taken until the session
starts, but that is not an evidenced submission cutoff: it goes to raw["session_at"] and
kp_deadline stays None). No INN, no
publication date, no МСП flag. «недоступно для просмотра» is a hidden value -> None.
223-ФЗ lots (`fz223`/`fz223u`) duplicate ЕИС and are skipped.

Card: `/procedures/{id}/positions` (name, qty, unit, unit price, payment and delivery terms) and
`/procedures/{id}/documents` (names and sizes). Downloading a file needs an `x-recaptcha` header,
so documents are listed but cannot be fetched; `raw["docs_need_recaptcha"]` says so. The API is
slow and sometimes answers 500 on positions: a failed positions call keeps the listing lot.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from decimal import Decimal

import httpx
from tenacity.wait import wait_base

from mprobot.core.models import DocRef, Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.core.text_parts import join_unique
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor, TransportError
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_get_capped
from mprobot.sources.platforms._shared import (
    after_page,
    aware,
    budget_spent,
    clean,
    money,
    next_word,
    start_of,
    usable_queries,
)

API = "https://api.onlc.ru/purchases/v1/public/procedures"
LISTING_URL = API
HUMAN_URL = "https://onlinecontract.ru/tenders/{id}"
MAX_BYTES = 5_000_000
PAGE_LIMIT = 100
TIMEOUT = httpx.Timeout(60.0, connect=15.0)
_HIDDEN = "недоступно для просмотра"
_CURRENCIES = {"RUR": "RUB", "RUB": "RUB", "USD": "USD", "EUR": "EUR", "CNY": "CNY"}


def _visible(raw: object) -> str | None:
    text = clean(raw)
    return None if text is None or text.lower() == _HIDDEN else text


def _total_pages(payload: bytes) -> int:
    try:
        total = json.loads(payload).get("meta", {}).get("total")
    except (ValueError, UnicodeDecodeError, AttributeError):
        return 1  # parse() reports the drift
    return -(-total // PAGE_LIMIT) if isinstance(total, int) and total > 0 else 1


def _vat_flag(use_nds: object, gross: Decimal | None, net: Decimal | None) -> bool | None:
    """True/False only from consistent explicit evidence; missing or conflicting -> None."""
    if gross is None or net is None or use_nds not in (0, 1, True, False):
        return None
    if use_nds and net < gross:
        return True
    if not use_nds and net == gross:
        return False
    return None


def _dec(raw: object) -> Decimal:
    return Decimal(str(raw)) if raw is not None else Decimal(0)


class OnlinecontractSource(BaseSource):
    name = "onlinecontract"
    supports_card = True

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None) -> None:
        self.client = client
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait

    async def _get(self, url: str, **kw) -> bytes:
        return await retrying_get_capped(self.client, url, max_bytes=MAX_BYTES, limiter=self.limiter,
                                         wait=self.wait, timeout=TIMEOUT,
                                         headers={"Accept": "application/json"}, **kw)

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        start, page = start_of(cursor, len(self.queries))
        n = 0
        for index in range(start, len(self.queries)):
            done = 0
            while True:
                params = {"filters[search]": self.queries[index], "filters[status]": "1", "include": "owner",
                          "limit": str(PAGE_LIMIT), "offset": str((page - 1) * PAGE_LIMIT),
                          "sort": "-firstPublicationTender"}
                payload = await self._get(LISTING_URL, params=params)
                done += 1
                n += 1
                nxt = after_page(index, page, _total_pages(payload))
                yield SourcePage(payload=payload, page_number=n,
                                 next_cursor=nxt or next_word(index, len(self.queries)), url=LISTING_URL)
                if nxt is None:
                    break
                if budget_spent(done):
                    return  # cap hit mid-word: the cursor keeps this word at its next page
                page = nxt["page"]
            page = 1

    def parse(self, page: SourcePage) -> ParsedLots:
        try:
            data = json.loads(page.payload, parse_float=Decimal)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ParseDriftError("onlinecontract: response is not JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ParseDriftError("onlinecontract: no data list in the response")
        return self.parse_rows(data["data"], self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        if row.get("fz223") or row.get("fz223u") or row.get("dir") != "B":
            return None  # 223-ФЗ mirror of ЕИС, or a sale
        ext = str(row["id"])
        title = clean(row.get("name"))
        if not title:
            raise ValueError(f"lot {ext} has no title")
        owner = row.get("owner") or {}
        gross = money(_dec(row.get("startPrice")))
        net = money(_dec(row.get("clearStartPrice")))
        with_vat = _vat_flag(row.get("useNDS"), gross, net)
        session = row.get("date")
        payment = _visible(row.get("paymentTerms")) or _visible(row.get("formOfPayment"))
        delivery_parts = [v for v in (_visible(row.get("deliveryPlace")), _visible(row.get("deliveryTerms")),
                                      _visible(row.get("deliveryTime"))) if v]
        delivery = join_unique(delivery_parts, "; ")
        evidence: dict[str, str] = {}
        if session:  # the session start is not a submission cutoff: kept in raw, kp_deadline stays None
            evidence["session_at"] = f"Дата торгов: {session}"
        if gross is not None:
            evidence["nmc"] = f"startPrice={row['startPrice']}, clearStartPrice={row.get('clearStartPrice')}"
        if with_vat is not None:
            evidence["nmc_with_vat"] = (f"useNDS={row.get('useNDS')}, nds={row.get('nds')}, "
                                        f"startPrice={row['startPrice']}, clearStartPrice={row.get('clearStartPrice')}")
        if delivery:
            evidence["delivery_text"] = delivery
        if payment:
            evidence["payment_text"] = payment
        return LotCandidate(
            platform=self.name,
            external_id=ext,
            url=HUMAN_URL.format(id=ext),
            title=title,
            customer_name=clean(owner.get("fullName")) or clean(owner.get("name")),
            nmc=gross,
            nmc_with_vat=with_vat,
            currency=_CURRENCIES.get(str(row.get("currencyCode"))),
            kp_deadline=None,
            procedure_type=clean(row.get("type")),
            payment_text=payment,
            delivery_text=delivery,
            raw={"session_at": aware(session, "date").isoformat() if session else None,
                 "nmc_without_vat": str(net) if net is not None else None, "vat_rate": row.get("nds"),
                 "rebidding": [row.get("reBiddingStart"), row.get("reBiddingEnd")], "listing": json.loads(
                     json.dumps(row, default=str))},
            evidence=evidence,
        )

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        base = f"{API}/{lot.external_id}"
        items: list[LotItem] = []
        payment = delivery = None
        try:
            positions = json.loads(await self._get(f"{base}/positions"), parse_float=Decimal).get("data") or []
        except TransportError:
            positions = []  # known flaky 500s: keep what the listing gave
        for pos in positions:
            name = clean(pos.get("name"))
            if not name:
                continue
            count = pos.get("totalCount")
            items.append(LotItem(name=name, qty=_dec(count) if count is not None else None,
                                 unit=clean(pos.get("unit")), unit_price=money(_dec(pos.get("price")))))
            payment = payment or _visible(pos.get("ownerSrok"))
            sklad = _visible(pos.get("ownerSklad"))
            delivery = delivery or (f"Срок поставки: {sklad}" if sklad else None)
        documents = json.loads(await self._get(f"{base}/documents")).get("data") or []
        docs = [
            DocRef(name=d.get("UserFileName") or d.get("Name"), url=f"{base}/documents/{d['ID']}",
                   size_hint=d.get("FileSize"))
            for d in documents if d.get("ID") and (d.get("UserFileName") or d.get("Name"))
        ]
        evidence = dict(lot.evidence)
        # card terms are concrete; the listing usually says only «Согласно договору»
        if payment:
            evidence["payment_text"] = Evidence(quote=payment, source="card", url=f"{base}/positions")
        if delivery:
            evidence["delivery_text"] = Evidence(quote=delivery, source="card", url=f"{base}/positions")
        return replace(
            lot,
            items=items or lot.items,
            payment_text=payment or lot.payment_text,
            delivery_text=delivery or lot.delivery_text,
            docs=docs,
            raw={**lot.raw, "docs_need_recaptcha": True},
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="onlinecontract",
    title="ONLINECONTRACT",
    transport="direct",
    allowlist=frozenset({"api.onlc.ru"}),
    factory=lambda settings, client: OnlinecontractSource(client, limiter=RateLimiter(1.0)),
    notes="listing + positions; document downloads need reCAPTCHA, so only the list is kept",
)
