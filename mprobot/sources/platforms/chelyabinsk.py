"""Челябинская обл.: Портал поставщиков Южного Урала (vendorportal.ru), small purchases.

Listing: POST /Market/OfferInvitationOpen/Search (form, XHR) with Filter.Status=4 («Прием
оферт»), every open invitation of the portal (~100), paged by 100: at most MAX_PAGES per run,
then the run ends and the cursor {page} resumes there; after the last page it resets to page 1. Card: public
/Market/OfferInvitationOpen/View/<id>?isReadOnly=True with items (name, unit, qty, description),
payment terms, delivery and documents (/Files/Download/<guid>, listed only). Times are UTC+5.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import AsyncIterator

from selectolax.lexbor import LexborHTMLParser, LexborNode

from mprobot.core.models import DocRef, Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.core.text_parts import join_unique
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor
from mprobot.sources.http import RateLimiter, retrying_get_capped, retrying_request_capped
from mprobot.sources.platforms._parsing import BROWSER_UA, YEKT, clean, ru_datetime, ru_money, ru_qty

BASE = "https://vendorportal.ru"
SEARCH_URL = f"{BASE}/Market/OfferInvitationOpen/Search"
VIEW_URL = f"{BASE}/Market/OfferInvitationOpen/View"
PAGE_SIZE = 100
MAX_PAGES = 5
MAX_BYTES = 10_000_000
REGION = "Челябинская область"
_FORM_EMPTY = ("Number", "TruCode", "BeginStartDate", "BeginEndDate", "EndingStartDate", "EndingEndDate",
               "PriceFrom", "PriceTo", "OrgName", "Name")
_WINDOW_RE = re.compile(r"с\s*(.+?)\s*по\s*(.+)$")


def _text(node: LexborNode | None) -> str | None:
    return clean(node.text()) if node is not None else None


def _cells(row: LexborNode) -> list[str]:
    return [_text(td) or "" for td in row.css("td")]


class ChelyabinskSource(BaseSource):
    name = "chelyabinsk"
    supports_card = True

    def __init__(self, client, limiter: RateLimiter | None = None, page_size: int = PAGE_SIZE,
                 max_pages: int = MAX_PAGES) -> None:
        self.client = client
        self.limiter = limiter or RateLimiter(1.0)
        self.page_size = page_size
        self.max_pages = max_pages

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        headers = {"User-Agent": BROWSER_UA, "X-Requested-With": "XMLHttpRequest"}
        raw_page = cursor.get("page", 1) if isinstance(cursor, dict) else 1
        page = raw_page if isinstance(raw_page, int) and raw_page >= 1 else 1
        for done in range(1, self.max_pages + 1):
            form = {"Filter.page": str(page), "Filter.pageSize": str(self.page_size), "Filter.Status": "4"}
            form.update({f"Filter.{k}": "" for k in _FORM_EMPTY})
            body = await retrying_request_capped(
                self.client, "POST", SEARCH_URL, max_bytes=MAX_BYTES, limiter=self.limiter,
                params={"page": page, "pageSize": self.page_size}, data=form, headers=headers,
            )
            more = len(self._rows(body)) >= self.page_size
            yield SourcePage(payload=body, page_number=done, next_cursor={"page": page + 1 if more else 1},
                             url=SEARCH_URL)
            if not more:
                return
            page += 1

    @staticmethod
    def _rows(payload: bytes) -> list[LexborNode]:
        table = LexborHTMLParser(payload.decode("utf-8", "replace")).css_first("table.tableList")
        return [tr for tr in table.css("tr") if tr.css("td")] if table is not None else []

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(self._rows(page.payload), self._lot)

    def _lot(self, row: LexborNode) -> LotCandidate:
        status, number, ptype, title, customer, window, offers, price = _cells(row)[:8]
        cust_name, _, inn = customer.rpartition("/")
        m = _WINDOW_RE.search(window)
        deadline_text = m.group(2) if m else None
        deadline = ru_datetime(deadline_text, YEKT, require_time=True)
        nmc = ru_money(price)
        evidence: dict[str, str] = {}
        if deadline is not None:
            evidence["kp_deadline"] = f"Срок подачи оферт: {window} (UTC+5)"
        if nmc is not None:
            evidence["nmc"] = f"Максимальная стоимость: {price}"
        return LotCandidate(
            platform=self.name,
            external_id=number,
            url=f"{VIEW_URL}/{number}?isReadOnly=True",
            title=title or number,
            customer_name=clean(cust_name) or clean(customer),
            customer_inn=inn.strip() if inn.strip().isdigit() else None,
            region=REGION,
            nmc=nmc,
            currency="RUB" if nmc is not None and "рубль" in price else None,
            published_at=ru_datetime(status, YEKT),
            kp_deadline=deadline,
            procedure_type=ptype or None,
            raw={"status": status, "has_offers": offers, "price_text": price, "window": window},
            evidence=evidence,
        )

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        body = await retrying_get_capped(self.client, f"{VIEW_URL}/{lot.external_id}", max_bytes=MAX_BYTES,
                                         limiter=self.limiter, params={"isReadOnly": "True"},
                                         headers={"User-Agent": BROWSER_UA})
        return self.parse_card(lot, body.decode("utf-8", "replace"))

    def parse_card(self, lot: LotCandidate, html: str) -> LotCandidate:
        tree = LexborHTMLParser(html)
        url = lot.url
        props: dict[str, str] = {}
        for tr in tree.css("table.propertyList tr"):
            th, td = tr.css_first("th"), tr.css_first("td")
            key = _text(th)
            if key and td is not None:
                key = key.split("$(", 1)[0]  # labels embed an inline hint script
                props[key.rstrip("*").rstrip(":").strip()] = _text(td) or ""

        items = []
        lots_table = tree.css_first("#offerinvitationlots table")
        for tr in lots_table.css("tr") if lots_table is not None else []:
            cells = _cells(tr)
            if len(cells) < 4 or not cells[0]:
                continue
            name, _category, unit, qty = cells[:4]
            desc = cells[4] if len(cells) > 4 else ""
            if desc and desc != name:
                name = f"{name} — {desc}"
            items.append(LotItem(name=name, qty=ru_qty(qty), unit=unit or None))

        evidence = dict(lot.evidence)
        payment = delivery = None
        deliveries = tree.css_first("#offerinvitationdeliveries table")
        for tr in deliveries.css("tr") if deliveries is not None else []:
            cells = _cells(tr)
            if len(cells) >= 4:
                _kind, terms, place, pay = cells[:4]
                payment = pay or None
                delivery = join_unique((terms, place), "; ")
                if payment:
                    evidence["payment_text"] = Evidence(f"Условия оплаты: {pay}", source="card", url=url)
                break

        docs = []
        for a in tree.css('#offerinvitationprojectattachments a[href^="/Files/Download/"]'):
            docs.append(DocRef(name=_text(a) or a.attributes["href"], url=f"{BASE}{a.attributes['href']}"))

        price = props.get("Максимальная цена товаров, работ, услуг", "")
        nmc = ru_money(price) if price else lot.nmc
        if nmc is not None:
            evidence["nmc"] = Evidence(f"Максимальная цена: {price}", source="card", url=url)
        currency = "RUB" if props.get("Валюта") == "Российский рубль" else lot.currency
        deadline = ru_datetime(props.get("Дата окончания подачи оферт"), YEKT, require_time=True)
        if deadline:
            evidence["kp_deadline"] = Evidence(props["Дата окончания подачи оферт"], source="card", url=url)
        return dataclasses.replace(
            lot,
            customer_name=props.get("Организация") or lot.customer_name,
            procedure_type=props.get("Тип закупки") or lot.procedure_type,
            nmc=nmc,
            currency=currency,
            kp_deadline=deadline or lot.kp_deadline,
            items=tuple(items) or lot.items,
            payment_text=payment or lot.payment_text,
            delivery_text=delivery or lot.delivery_text,
            docs=tuple(docs) or lot.docs,
            raw={**lot.raw, "card": props},
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="chelyabinsk",
    title="Челябинская обл. — Портал поставщиков Южного Урала (vendorportal.ru)",
    transport="ru",
    allowlist=frozenset({"vendorportal.ru"}),
    factory=lambda settings, client: ChelyabinskSource(client),
    notes="all open invitations (Status=4), public card with items, payment, docs; low volume",
)
