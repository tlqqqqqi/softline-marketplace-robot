"""Росэлторг (roseltorg.ru): commercial procedures (Росэлторг.Бизнес and COM sections).

Listing: GET /procedures/search_ajax?place=com&query_field=<word>&page=<n> returns an HTML
fragment of 10 `div.search-results__item`. Search is fuzzy and has no status filter, so only rows
whose status reads «Прием заявок» are kept. The organizer (with INN) is the listing's customer
until the card names the real customer.

Card: GET /procedure/<number>/<lot> (SSR HTML) holds items (name, OKPD2, qty, unit, price),
price with/without VAT, payment terms, customer + INN, publication date, place of delivery and
the documents (business.roseltorg.ru/api/v1/documents/<uuid>, listed only).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import AsyncIterator

from selectolax.lexbor import LexborHTMLParser, LexborNode

from mprobot.core.models import DocRef, Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor
from mprobot.sources.http import RateLimiter, retrying_get_capped
from mprobot.sources.platforms._parsing import BROWSER_UA, MSK, clean, ru_datetime, ru_money, ru_qty

BASE = "https://www.roseltorg.ru"
LISTING_URL = f"{BASE}/procedures/search_ajax"
WORDS = (
    "лицензии", "программное обеспечение", "неисключительных", "антивирус", "Kaspersky", "Касперский",
    "1С", "Astra Linux", "КриптоПро", "Microsoft", "Windows", "ViPNet",
)
MAX_BYTES = 10_000_000
HEADERS = {
    "User-Agent": BROWSER_UA,
    "X-Requested-With": "XMLHttpRequest",
    "Referer": f"{BASE}/search/business",
}
_INN_RE = re.compile(r"ИНН\s*(\d{10,12})")
_REGION_RE = re.compile(r"^\d+\.\s*")


def _text(node: LexborNode | None) -> str | None:
    return clean(node.text()) if node is not None else None


class RoseltorgSource(BaseSource):
    name = "roseltorg"
    supports_card = True

    def __init__(self, client, words: tuple[str, ...] = WORDS, max_pages: int = 2,
                 limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.words = words
        self.max_pages = max_pages
        self.limiter = limiter or RateLimiter(1.0)

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        number = 0
        for index, word in enumerate(self.words):
            for page in range(1, self.max_pages + 1):
                params = {"place": "com", "query_field": word, "page": page}
                body = await retrying_get_capped(self.client, LISTING_URL, max_bytes=MAX_BYTES,
                                                 limiter=self.limiter, params=params, headers=HEADERS)
                number += 1
                yield SourcePage(payload=body, page_number=number, next_cursor={"word": index, "page": page},
                                 url=LISTING_URL)
                if body.count(b'class="search-results__item ') < 10:
                    break

    def parse(self, page: SourcePage) -> ParsedLots:
        tree = LexborHTMLParser(page.payload.decode("utf-8", "replace"))
        return self.parse_rows(tree.css("div.search-results__item"), self._lot)

    def _lot(self, node: LexborNode) -> LotCandidate | None:
        status = _text(node.css_first(".search-results__status")) or ""
        if not status.startswith("Прием заявок"):
            return None  # finished, cancelled, not yet open
        link = node.css_first("a.search-results__link--description")
        href = link.attributes["href"]
        external_id = href.removeprefix("/procedure/")
        customer = node.css_first(".search-results__customer")
        tooltip = customer.css_first("p").attributes.get("title", "") if customer is not None else ""
        inn = _INN_RE.search(clean(tooltip) or "")
        region = _text(node.css_first(".search-results__region"))
        sum_node = node.css_first(".search-results__sum p.desktop")
        price_text = _text(sum_node)
        nmc = ru_money(price_text)
        deadline_text = _text(node.css_first(".search-results__time"))
        evidence: dict[str, str] = {}
        if deadline_text:
            evidence["kp_deadline"] = f"Окончание приема заявок {deadline_text}"
        if nmc is not None:
            evidence["nmc"] = f"НМЦ {price_text}"
        return LotCandidate(
            platform=self.name,
            external_id=external_id,
            url=f"{BASE}{href}",
            title=_text(link) or external_id,
            customer_name=_text(customer.css_first("a")) if customer is not None else None,
            customer_inn=inn.group(1) if inn else None,
            region=_REGION_RE.sub("", region) if region else None,
            nmc=nmc,
            currency="RUB" if nmc is not None and "₽" in (price_text or "") else None,
            kp_deadline=ru_datetime(deadline_text, MSK),
            procedure_type=_text(node.css_first(".search-results__type")),
            raw={"status": status, "section": _text(node.css_first(".search-results__section")),
                 "price_text": price_text or _text(node.css_first(".lot-item__nmc"))},
            evidence=evidence,
        )

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        body = await retrying_get_capped(self.client, lot.url, max_bytes=MAX_BYTES, limiter=self.limiter,
                                         headers={"User-Agent": BROWSER_UA})
        return self.parse_card(lot, body.decode("utf-8", "replace"))

    def parse_card(self, lot: LotCandidate, html: str) -> LotCandidate:
        tree = LexborHTMLParser(html)
        url = lot.url
        evidence = dict(lot.evidence)

        items = []
        for unit in tree.css(".lot-units__item"):
            okpd = _text(unit.css_first(".lot-unit__okpd-name")) or ""
            okpd_code, _, okpd_name = okpd.partition(" ")
            name_node = unit.css_first(".lot-unit__name")
            name = _text(name_node)
            if not name or "lot-unit__name--grey" in (name_node.attributes.get("class") or ""):
                name = clean(okpd_name) or okpd_code
            price = unit.css_first(".lot-unit__price")
            items.append(LotItem(
                name=name,
                qty=ru_qty(_text(unit.css_first(".lot-unit__quantity"))),
                unit=_text(unit.css_first(".lot-unit__okei")),
                unit_price=ru_money(_text(price)) if price is not None else None,
                okpd2=okpd_code or None,
            ))

        info: dict[str, str] = {}
        for block in tree.css(".lot-card-info, .lot-item__infoblock"):
            title = _text(block.css_first(".lot-card-info__title"))
            value = _text(block.css_first(".lot-card-info__value"))
            if title and value and title not in info:
                info[title] = value

        nmc, with_vat, currency = lot.nmc, lot.nmc_with_vat, lot.currency
        price_node = tree.css_first(".lot-price")
        if price_node is not None:
            meta = price_node.css_first('meta[itemprop="price"]')
            price_text = meta.attributes.get("content") if meta is not None else _text(price_node)
            nmc = ru_money(price_text.replace(".", ",") if price_text else None)
            vat = _text(price_node.css_first(".lot-price__nds")) or ""
            with_vat = True if vat == "с НДС" else False if vat == "без НДС" else None
            cur = price_node.css_first('meta[itemprop="priceCurrency"]')
            currency = (cur.attributes.get("content") if cur is not None else None) or currency
            if nmc is not None:
                evidence["nmc"] = Evidence(_text(price_node) or "", source="card", url=url)

        customer_name, customer_inn = lot.customer_name, lot.customer_inn
        customer = tree.css_first(".customer-item")
        if customer is not None:
            customer_name = _text(customer.css_first(".customer-name")) or customer_name
            inn = _INN_RE.search(_text(customer.css_first(".customer-inn")) or "")
            customer_inn = inn.group(1) if inn else customer_inn
            evidence["customer_inn"] = Evidence(_text(customer) or "", source="card", url=url)

        published = deadline = None
        for step in tree.css(".lot-steps__heading"):
            title = _text(step.css_first(".lot-steps__title"))
            desc = _text(step.css_first(".lot-steps__description"))
            if title == "Публикация извещения" and published is None:
                published = ru_datetime(desc, MSK)
            elif title == "Прием заявок" and deadline is None:
                deadline = ru_datetime(desc, MSK)

        payment = info.get("Условия оплаты")
        if payment:
            evidence["payment_text"] = Evidence(f"Условия оплаты: {payment}", source="card", url=url)
        delivery = _text(tree.css_first(".lot-delivery__text"))
        lot_area = " ".join(v for k, v in info.items())
        msp_only = True if "МСП" in lot_area else lot.msp_only

        docs = []
        seen: set[str] = set()
        for a in tree.css("a.lot-docs__file"):
            href = a.attributes.get("href")
            if href and href not in seen:
                seen.add(href)
                docs.append(DocRef(name=clean(a.attributes.get("title")) or _text(a) or href, url=href))

        return dataclasses.replace(
            lot,
            items=tuple(items) or lot.items,
            nmc=nmc,
            nmc_with_vat=with_vat,
            currency=currency,
            customer_name=customer_name,
            customer_inn=customer_inn,
            published_at=published or lot.published_at,
            kp_deadline=deadline or lot.kp_deadline,
            procedure_type=info.get("Способ проведения") or lot.procedure_type,
            payment_text=payment or lot.payment_text,
            delivery_text=delivery or lot.delivery_text,
            msp_only=msp_only,
            docs=tuple(docs) or lot.docs,
            raw={**lot.raw, "card_info": info},
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="roseltorg",
    title="Росэлторг (коммерческие закупки)",
    transport="direct",
    allowlist=frozenset({"www.roseltorg.ru", "business.roseltorg.ru"}),
    factory=lambda settings, client: RoseltorgSource(client),
    notes="ajax search per word (place=com), «Прием заявок» only; SSR card for items, VAT, payment, docs",
)
