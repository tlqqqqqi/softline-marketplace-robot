"""Мосрег - Электронный магазин Московской области (market.mosreg.ru).

Listing: POST api.market.mosreg.ru/api/Trade/GetTradesForParticipantOrAnonymous, one search per
query word from `core.queries` (tradeName), state 15 = «Прием предложений». The grid answers 500
when the body deviates from the browser's (null string filters, missing tradeState), so the body
below mirrors it exactly. Rows whose title does not name software are skipped (the platform's
search is a loose substring match, «ПО» hits «поставка»).

Card: SSR HTML /Trade/ViewTrade/{id} (customer + INN, items with qty/unit/unit price, СМП flag,
deadline, source platform) plus the JSON documents list /api/Trade/{id}/GetTradeDocuments.
Payment terms are not on the card (they live in the attached draft contract).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation

from selectolax.lexbor import LexborHTMLParser

from mprobot.core.models import Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES, text_mentions_software
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor
from mprobot.sources.doc_links import filter_doc_links
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_request_capped

API = "https://api.market.mosreg.ru"
SITE = "https://market.mosreg.ru"
LISTING_URL = f"{API}/api/Trade/GetTradesForParticipantOrAnonymous"
IT_CATEGORY_ID = 1099992  # «Информационные технологии, связь, компьютеры и электроника»
PER_PAGE = 100
MAX_PAGES_PER_QUERY = 5
MAX_BYTES = 20 * 1024 * 1024
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36",
    "Accept": "application/json",
    "Origin": SITE,
    "Referer": f"{SITE}/Trade",
}


def listing_body(query: str, page: int) -> dict:
    return {
        "page": page, "itemsPerPage": PER_PAGE, "tradeState": "15", "tradeName": query,
        "OnlyTradesWithMyApplications": False, "sortingParams": [], "filterPriceMin": "",
        "filterPriceMax": "", "filterDateFrom": None, "filterDateTo": None,
        "filterFillingApplicationEndDateFrom": None, "FilterFillingApplicationEndDateTo": None,
        "filterTradeEasuzNumber": "", "showOnlyOwnTrades": False, "showApprovementTrades": False,
        "IsImmediate": False, "UsedClassificatorType": None, "classificatorCodes": [],
        "CustomerFullNameOrInn": "", "CustomerAddress": "", "Koz2Value": "",
        "ParticipantHasApplicationsOnTrade": "", "ProductPriceMin": "", "ProductPriceMax": "", "DeliveryPlace": "",
    }


def card_url(trade_id: int | str) -> str:
    return f"{SITE}/Trade/ViewTrade/{trade_id}"


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _num(text: str | None) -> Decimal | None:
    """«11 467,80» / «3,00000000000» / «3822,60000» -> Decimal."""
    if not text:
        return None
    cleaned = re.sub(r"[\s ]", "", text).replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace(" ", " ")).strip()


def _label_values(nodes, label_css: str) -> dict[str, str]:
    """Each node = one «Label: value» block; first occurrence of a label wins."""
    out: dict[str, str] = {}
    for node in nodes:
        label_node = node.css_first(label_css)
        if label_node is None:
            continue
        label = _clean(label_node.text()).rstrip(":").strip()
        value = _clean(node.text(separator=" "))
        value = value[len(_clean(label_node.text())):].strip() if value.startswith(_clean(label_node.text())) else value
        out.setdefault(label, value)
    return out


def parse_card(html: str) -> dict:
    """Card HTML -> {fields: {label: value}, items: [{label: value}], smp: bool}."""
    tree = LexborHTMLParser(html)
    fields = _label_values(tree.css(".infoBlock"), ".infoBlock__label")
    items = [
        _label_values(block.css("p"), ".grayText")
        for block in tree.css(".outputResults__oneResult")
    ]
    return {
        "fields": fields,
        "items": [i for i in items if i],
        "smp": tree.css_first(".view-trade-flag.smp") is not None,
    }


def region_from_address(address: str) -> str | None:
    """«140405, Московская обл, Коломна г, ...» -> «Московская область»; «г. Москва» -> «Москва»."""
    if re.search(r"московская\s+обл", address, re.IGNORECASE):
        return "Московская область"
    if re.search(r"(^|[\s,])(г\.?\s*москва|москва\s+г\.?)(?=[\s,]|$)", address, re.IGNORECASE):
        return "Москва"
    return None


class MosregSource(BaseSource):
    name = "mosreg"
    supports_card = True

    def __init__(self, client: SourceHttpClient | None, queries: tuple[str, ...] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.queries = queries
        self.limiter = limiter or RateLimiter(1.0)

    async def _request(self, method: str, url: str, **kwargs) -> bytes:
        if self.client is None:
            raise RuntimeError("mosreg: no HTTP client")
        return await retrying_request_capped(
            self.client, method, url, max_bytes=MAX_BYTES, limiter=self.limiter, headers=HEADERS, **kwargs
        )

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        """Cursor {"q": query index, "page": next page}; the cycle restarts after the last query."""
        qi = int(cursor.get("q", 0))
        page = int(cursor.get("page", 1))
        if qi >= len(self.queries):
            qi, page = 0, 1
        number = 0
        while qi < len(self.queries):
            payload = await self._request("POST", LISTING_URL, json=listing_body(self.queries[qi], page))
            data = json.loads(payload)
            total_pages = int(data.get("totalpages") or 0)
            if page < min(total_pages, MAX_PAGES_PER_QUERY):
                nxt = {"q": qi, "page": page + 1}
            else:
                nxt = {"q": qi + 1, "page": 1}
            number += 1
            yield SourcePage(payload=payload, page_number=number, next_cursor=nxt,
                             url=f"{LISTING_URL}#q={self.queries[qi]}&page={page}")
            qi, page = nxt["q"], nxt["page"]

    def parse(self, page: SourcePage) -> ParsedLots:
        data = json.loads(page.payload)
        return self.parse_rows(data.get("invdata") or [], self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        title = _clean(row["TradeName"])
        if not text_mentions_software(title):
            return None
        priced = bool(row.get("IsInitialPriceDefined")) and row.get("InitialPrice") is not None
        nmc = Decimal(str(row["InitialPrice"])) if priced else None
        source_name = row.get("SourcePlatformName")
        evidence: dict[str, Evidence] = {
            "title": Evidence(quote=title),
            "kp_deadline": Evidence(quote=f"FillingApplicationEndDate: {row.get('FillingApplicationEndDate')}"),
            "msp_only": Evidence(quote=f"IsSmp: {row.get('IsSmp')}"),
        }
        if nmc is not None:
            evidence["nmc"] = Evidence(quote=f"InitialPrice: {row['InitialPrice']}")
        return LotCandidate(
            platform=self.name,
            external_id=str(row["Id"]),
            url=card_url(row["Id"]),
            title=title,
            customer_name=_clean(row["CustomerFullName"]) if row.get("CustomerFullName") else None,
            region=None,  # not in the listing; the card address gives it
            nmc=nmc,
            nmc_with_vat=None,  # «в т.ч. НДС при наличии»: VAT basis not stated
            currency="RUB" if nmc is not None else None,
            published_at=_dt(row.get("PublicationDate")),
            kp_deadline=_dt(row.get("FillingApplicationEndDate")),
            procedure_type=f"Закупка малого объема ({source_name})" if source_name else "Закупка малого объема",
            msp_only=bool(row["IsSmp"]) if row.get("IsSmp") is not None else None,
            raw=row,
            evidence=evidence,
        )

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        url = card_url(lot.external_id)
        html = (await self._request("GET", url)).decode("utf-8", errors="replace")
        docs_json = await self._request("GET", f"{API}/api/Trade/{lot.external_id}/GetTradeDocuments")
        return enrich(lot, html, json.loads(docs_json))


def _item_quote(i: LotItem) -> str:
    name = i.name if len(i.name) <= 120 else i.name[:119] + "…"
    parts = [f"{name} x {i.qty} {i.unit or ''}".strip()]
    if i.unit_price is not None:
        parts.append(f"по {i.unit_price} ₽ (в т.ч. НДС при наличии)")
    if i.okpd2:
        parts.append(f"ОКПД2 {i.okpd2}")
    return ", ".join(parts)


def enrich(lot: LotCandidate, html: str, documents: list[dict]) -> LotCandidate:
    """Pure: merge card HTML + documents JSON into the listing lot."""
    url = card_url(lot.external_id)
    card = parse_card(html)
    fields = card["fields"]
    evidence = dict(lot.evidence)

    def ev(key: str, quote: str, limit: int = 500) -> None:
        evidence[key] = Evidence(quote=quote[:limit], source="card", url=url)

    changes: dict = {}
    name = fields.get("Полное наименование")
    if name:
        changes["customer_name"] = name
        ev("customer_name", f"Полное наименование: {name}")
    inn = fields.get("ИНН")
    if inn and re.fullmatch(r"\d{10}|\d{12}", inn):
        changes["customer_inn"] = inn
        ev("customer_inn", f"ИНН: {inn}")
    deadline = fields.get("Дата окончания подачи предложений")
    if deadline:
        changes["kp_deadline"] = datetime.fromisoformat(deadline)
        ev("kp_deadline", f"Дата окончания подачи предложений: {deadline}")
    mck = fields.get("МЦК, ₽")
    if mck and _num(mck) is not None:
        changes["nmc"] = _num(mck)
        changes["currency"] = "RUB"
        ev("nmc", f"МЦК, ₽: {mck}")
    if card["smp"]:  # only the badge is explicit; its absence proves nothing
        changes["msp_only"] = True
        ev("msp_only", "СМП: Закупка, участниками которой являются только субъекты МСП")
    contract_bits = [
        f"{k}: {fields[k]}" for k in ("Платформа источник", "Плановая дата заключения договора",
                                      "р/н лота позиции плана-графика ЕАСУЗ") if fields.get(k)
    ]
    if contract_bits:
        changes["contract_text"] = "; ".join(contract_bits)
        ev("contract_text", changes["contract_text"])
    address = fields.get("Адрес места нахождения")
    region = region_from_address(address) if address else None
    changes["region"] = region
    evidence.pop("region", None)
    if region:
        ev("region", f"Адрес места нахождения: {address}")

    items = []
    for item in card["items"]:
        item_name = item.get("Детализированное наименование") or item.get("Наименование товара, работ, услуг")
        if not item_name:
            continue
        okpd2 = item.get("Код классификатор") if item.get("Тип классификатор") == "ОКПД2" else None
        items.append(LotItem(
            name=item_name,
            qty=_num(item.get("Количество")),
            unit=item.get("Единицы измерения") or None,
            unit_price=_num(item.get("Стоимость единицы продукции ( в т.ч. НДС при наличии)")),
            okpd2=okpd2,
        ))
    if items:
        changes["items"] = tuple(items)
        ev("items", "; ".join(_item_quote(i) for i in items), limit=2000)
    docs, dropped = filter_doc_links(
        ((d.get("FileName") or d.get("UserFileNameFromOuterSystem") or "document", d["Url"])
         for d in documents if d.get("Url")),
        url, DESCRIPTOR.allowlist,
    )
    changes["docs"] = docs
    if dropped:
        ev("docs", "отброшены ссылки вне площадки: " + ", ".join(d["url"] for d in dropped))
    evidence["payment_text"] = Evidence(
        quote="Условия оплаты на карточке не указаны (см. проект контракта во вложениях)", source="card", url=url
    )
    raw = {**lot.raw, "card": {"fields": fields, "items": card["items"], "smp": card["smp"]},
           "documents": documents}
    if dropped:
        raw["dropped_docs"] = dropped
    return replace(lot, raw=raw, evidence=evidence, **changes)


DESCRIPTOR = SourceDescriptor(
    id="mosreg",
    title="Электронный магазин Московской области (market.mosreg.ru)",
    transport="direct",
    allowlist=frozenset({"market.mosreg.ru", "api.market.mosreg.ru", "easuz.mosreg.ru", "api.zakupki.mos.ru"}),
    factory=lambda settings, client: MosregSource(client),
    schedule_minutes=60,
    notes="short windows (1-3 days): poll hourly; payment terms only in the draft contract attachment",
    extra={"it_category_id": IT_CATEGORY_ID},
)
