"""ЭТП ГПБ - Торговый портал (price requests), etpgpb.ru.

Listing: JSON:API GET /api/v2/procedures/?procedure[section][0]=trade_portal&procedure[stage][0]=accepting
&search=<word>, one search per query word from `core.queries`. The search is fuzzy full-text, so
rows whose title does not name software are skipped locally.

Card: SSR (Nuxt) HTML at etpgpb.ru<rebranding_truncated_path>: full customer name, «Начальная цена
с НДС», answer deadline, payment/delivery text, legal regime, the item list (name, qty, unit) and
the documents (files on etp.gpb.ru, a host with a Минцифры CA chain the gov transport trusts).
No INN and no explicit МСП flag on the card.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from selectolax.lexbor import LexborHTMLParser

from mprobot.core.models import Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES, text_mentions_software
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor
from mprobot.sources.doc_links import filter_doc_links
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_request_capped

SITE = "https://etpgpb.ru"
LISTING_URL = f"{SITE}/api/v2/procedures/"
PER_PAGE = 100
MAX_PAGES_PER_QUERY = 3
MAX_BYTES = 20 * 1024 * 1024
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36",
    "Accept": "application/json, text/html",
}


def listing_params(query: str, page: int) -> dict:
    return {
        "per": PER_PAGE, "page": page, "procedure[stage][0]": "accepting",
        "procedure[section][0]": "trade_portal", "search": query,
    }


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").replace(" ", " ")).strip()


def _num(text: str | None) -> Decimal | None:
    if not text:
        return None
    cleaned = re.sub(r"[^\d.,]", "", text).replace(",", ".")
    try:
        return Decimal(cleaned) if cleaned else None
    except InvalidOperation:
        return None


def _card_dt(text: str | None) -> datetime | None:
    """«30.11.2026 06:00Z» (the card renders UTC with a Z) -> aware datetime."""
    m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2})Z", _clean(text))
    if not m:
        return None
    d, mo, y, h, mi = map(int, m.groups())
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


def parse_card(html: str) -> dict:
    """Card HTML -> {fields: {dt: dd}, items: [(name, qty, unit)], docs: [(name, url)]}."""
    tree = LexborHTMLParser(html)
    fields: dict[str, str] = {}
    for dt in tree.css("dt"):
        dd = dt.next
        while dd is not None and dd.tag != "dd":
            dd = dd.next
        if dd is not None:
            fields.setdefault(_clean(dt.text()), _clean(dd.text(separator=" ")))
    items = []
    for row in tree.css(".procedureCardUnitList__item"):
        if "procedureCardUnitList__item--headItem" in (row.attributes.get("class") or ""):
            continue
        cell = {
            key: row.css_first(f".procedureCardUnitList__itemTd--{key}")
            for key in ("name", "quantity", "okei")
        }
        if cell["name"] is None:
            continue
        items.append(tuple(_clean(c.text()) if c is not None else "" for c in cell.values()))
    docs: dict[str, str] = {}
    for node in tree.css(".procedureDocItem"):
        link = node.css_first("a[href]")
        if link is None:
            continue
        href = link.attributes.get("href") or ""
        if href and href not in docs:
            name = next((_clean(a.text()) for a in node.css("a[href]") if _clean(a.text())), "")
            docs[href] = name or "document"
    return {"fields": fields, "items": items, "docs": [(n, u) for u, n in docs.items()]}


class EtpgpbSource(BaseSource):
    name = "etpgpb"
    supports_card = True

    def __init__(self, client: SourceHttpClient | None, queries: tuple[str, ...] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.queries = queries
        self.limiter = limiter or RateLimiter(1.0)

    async def _get(self, url: str, **kwargs) -> bytes:
        if self.client is None:
            raise RuntimeError("etpgpb: no HTTP client")
        return await retrying_request_capped(
            self.client, "GET", url, max_bytes=MAX_BYTES, limiter=self.limiter, headers=HEADERS, **kwargs
        )

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        """Cursor {"q": query index, "page": next page}; restarts after the last query."""
        qi = int(cursor.get("q", 0))
        page = int(cursor.get("page", 1))
        if qi >= len(self.queries):
            qi, page = 0, 1
        number = 0
        while qi < len(self.queries):
            payload = await self._get(LISTING_URL, params=listing_params(self.queries[qi], page))
            meta = json.loads(payload).get("meta") or {}
            total_pages = int(meta.get("total_pages") or 0)
            if page < min(total_pages, MAX_PAGES_PER_QUERY):
                nxt = {"q": qi, "page": page + 1}
            else:
                nxt = {"q": qi + 1, "page": 1}
            number += 1
            yield SourcePage(payload=payload, page_number=number, next_cursor=nxt,
                             url=f"{LISTING_URL}?search={self.queries[qi]}&page={page}")
            qi, page = nxt["q"], nxt["page"]

    def parse(self, page: SourcePage) -> ParsedLots:
        data = json.loads(page.payload)
        return self.parse_rows(data.get("data") or [], self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        a = row["attributes"]
        title = _clean(a["title"])
        if not text_mentions_software(title):
            return None
        amount = _num(a.get("amount"))
        nmc = amount if amount else None  # null or 0 = price not stated
        regions = a.get("lot_regions") or []
        evidence: dict[str, Evidence] = {
            "title": Evidence(quote=title),
            "kp_deadline": Evidence(quote=f"end_registration: {a.get('end_registration')}"),
        }
        currency = (a.get("currency_name") or None) if nmc is not None else None
        if nmc is not None:
            evidence["nmc"] = Evidence(quote=f"amount: {a['amount']} {a.get('currency_name') or ''}".strip())
        if currency:
            evidence["currency"] = Evidence(quote=f"currency_name: {currency}")
        return LotCandidate(
            platform=self.name,
            external_id=str(a["registry_number"]),
            url=SITE + (a.get("rebranding_truncated_path") or f"/procedures/price_request/{a['registry_number']}/"),
            title=title,
            customer_name=_clean(a.get("company_name")) or None,
            region=", ".join(regions) or None,
            nmc=nmc,
            nmc_with_vat=None,
            currency=currency,
            published_at=datetime.fromisoformat(a["date_published"]) if a.get("date_published") else None,
            kp_deadline=datetime.fromisoformat(a["end_registration"]) if a.get("end_registration") else None,
            procedure_type=a.get("procedure_type_name") or None,
            msp_only=None,
            raw=row,
            evidence=evidence,
        )

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        html = (await self._get(lot.url)).decode("utf-8", errors="replace")
        return enrich(lot, html)


def enrich(lot: LotCandidate, html: str) -> LotCandidate:
    """Pure: merge the card HTML into the listing lot."""
    card = parse_card(html)
    f = card["fields"]
    evidence = dict(lot.evidence)
    changes: dict = {}

    def ev(key: str, quote: str) -> None:
        evidence[key] = Evidence(quote=quote[:500], source="card", url=lot.url)

    if f.get("Наименование организации"):
        changes["customer_name"] = f["Наименование организации"]
        ev("customer_name", f"Наименование организации: {f['Наименование организации']}")
    price_with_vat = f.get("Начальная цена с НДС")
    value = _num(price_with_vat)
    if value:  # «Не указано» leaves the listing price and its quote alone
        quote = f"Начальная цена с НДС: {price_with_vat}"
        changes["nmc"] = value
        changes["nmc_with_vat"] = True
        ev("nmc", quote)
        ev("nmc_with_vat", quote)
        if f.get("Валюта"):
            changes["currency"] = f["Валюта"]
            ev("currency", f"Валюта: {f['Валюта']}")
        elif "₽" in price_with_vat:
            changes["currency"] = "RUB"
            ev("currency", quote)
        else:
            changes["currency"] = lot.currency
    deadline = _card_dt(f.get("Дата предоставления ответа на запрос"))
    if deadline is not None:
        changes["kp_deadline"] = deadline
        ev("kp_deadline", f"Дата предоставления ответа на запрос: {f['Дата предоставления ответа на запрос']}")
    for key, label in (("payment_text", "Условия оплаты и доставки"),
                       ("delivery_text", "Место поставки товаров/выполнения работ/оказания услуг"),
                       ("contract_text", "Правовое регулирование закупки")):
        if f.get(label):
            changes[key] = f[label]
            ev(key, f"{label}: {f[label]}")
    if f.get("Способ закупки"):
        changes["procedure_type"] = f["Способ закупки"]
    items = [LotItem(name=name, qty=_num(qty), unit=unit or None) for name, qty, unit in card["items"] if name]
    if items:
        changes["items"] = tuple(items)
        ev("items", "; ".join(f"{i.name} x {i.qty} {i.unit or ''}".strip() for i in items))
    docs, dropped = filter_doc_links(card["docs"], lot.url, DESCRIPTOR.allowlist)
    changes["docs"] = docs
    if dropped:
        ev("docs", "отброшены ссылки вне площадки: " + ", ".join(d["url"] for d in dropped))
    smp_docs = [d.name for d in docs if re.search(r"СМП|МСП", d.name)]
    if smp_docs:  # a hint only: no explicit МСП field on this platform
        ev("msp_only", f"документ: {smp_docs[0]}")
    raw = {**lot.raw, "card": {"fields": f, "items": card["items"], "docs": card["docs"]}}
    if dropped:
        raw["dropped_docs"] = dropped
    return replace(lot, raw=raw, evidence=evidence, **changes)


DESCRIPTOR = SourceDescriptor(
    id="etpgpb",
    title="ЭТП ГПБ - Торговый портал",
    transport="gov",
    allowlist=frozenset({"etpgpb.ru", "etp.gpb.ru"}),
    factory=lambda settings, client: EtpgpbSource(client),
    schedule_minutes=90,
    notes="price requests; no INN and no МСП field; docs on etp.gpb.ru (Минцифры CA)",
)
