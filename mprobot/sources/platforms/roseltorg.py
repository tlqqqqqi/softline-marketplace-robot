"""Росэлторг (roseltorg.ru): commercial procedures (Росэлторг.Бизнес and COM sections).

Listing: GET /procedures/search_ajax?place=com&query_field=<word>&page=<n> returns an HTML
fragment of 10 `div.search-results__item`. Search is fuzzy and has no status filter, so only rows
whose status reads «Прием заявок» are kept. A full page means more may follow: up to `max_pages`
pages per word, deeper results are old/closed procedures. The cursor {i, page} names the next
request; a completed scan resets it to the first word. The listing names the organiser (with INN),
not the customer: both go to raw, the customer comes from the card only.

Card: GET /procedure/<number>/<lot> (SSR HTML) holds items (name, OKPD2, qty, unit, price),
price with/without VAT, payment terms, customer + INN, publication date, place of delivery and
the documents (business.roseltorg.ru/api/v1/documents/<uuid>, listed only).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import AsyncIterator
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from mprobot.core.models import DocRef, Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.sources.base import BaseSource, ParsedLots, SourceDescriptor
from mprobot.sources.http import RateLimiter, retrying_get_capped
from mprobot.sources.platforms._parsing import BROWSER_UA, MSK, clean, ru_datetime, ru_money, ru_qty
from mprobot.sources.platforms._shared import MAX_PAGES_PER_WORD, next_word, start_of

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
ALLOWED_HOSTS = frozenset({"www.roseltorg.ru", "business.roseltorg.ru", "com.roseltorg.ru"})
PAGE_ROWS = 10
_MSP = r"(?:субъект\w*\s+)?(?:МСП|малого\s+и\s+среднего\s+предпринимательства)"
_MSP_RE = re.compile(
    r"(?<!не\s)(?:только|исключительно)\s+(?:среди|из\s+числа)\s+" + _MSP
    + r"|участник\w*\s+(?:закупки\s+)?(?:могут\s+быть|являются)\s+(?<!не\s)(?:только|исключительно)\s+" + _MSP,
    re.I,
)
_NEGATION_RE = re.compile(r"\bне\s+(?:является|являются|проводится|распространя\w*|только)\b", re.I)
# a bare «только среди МСП» counts only next to a participation noun (the procurement, its participants/bids)
_BARE_MSP_RE = re.compile(r"(?<!не\s)(?:только|исключительно)\s+(?:среди|из\s+числа)\s+" + _MSP, re.I)
_PARTICIPATION_RE = re.compile(r"участ\w*|закуп\w*|заявк\w*|заявок", re.I)
_PAYMENT_FIELD_RE = re.compile(r"оплат|аванс|расч[её]т|платеж|платёж", re.I)


def msp_restriction(text: str | None) -> bool | None:
    """True only for an explicit «only SMEs may take part» clause; anything else is unknown (None)."""
    if not text:
        return None
    for clause in re.split(r"[.;\n]", text):
        m = _MSP_RE.search(clause)
        if not m or _NEGATION_RE.search(clause):
            continue
        if _BARE_MSP_RE.fullmatch(m.group(0)) and not _PARTICIPATION_RE.search(clause):
            continue
        return True
    return None


def doc_url(href: str | None, page_url: str) -> str | None:
    """Resolve a document href against the card; keep https links on the platform's own hosts only."""
    if not href or not href.strip():
        return None
    try:
        url = urljoin(page_url, href.strip())
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:  # malformed authority ('https://['): drop the link, never the card
        return None
    return url if parts.scheme == "https" and host in ALLOWED_HOSTS else None


def _text(node: LexborNode | None) -> str | None:
    return clean(node.text()) if node is not None else None


class RoseltorgSource(BaseSource):
    name = "roseltorg"
    supports_card = True

    def __init__(self, client, words: tuple[str, ...] = WORDS, max_pages: int = MAX_PAGES_PER_WORD,
                 limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.words = words
        self.max_pages = max_pages
        self.limiter = limiter or RateLimiter(1.0)

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        start, page = start_of(cursor, len(self.words))
        number = 0
        for index in range(start, len(self.words)):
            while True:
                params = {"place": "com", "query_field": self.words[index], "page": page}
                body = await retrying_get_capped(self.client, LISTING_URL, max_bytes=MAX_BYTES,
                                                 limiter=self.limiter, params=params, headers=HEADERS)
                number += 1
                more = body.count(b'class="search-results__item ') >= PAGE_ROWS and page < self.max_pages
                nxt = {"i": index, "page": page + 1} if more else next_word(index, len(self.words))
                yield SourcePage(payload=body, page_number=number, next_cursor=nxt, url=LISTING_URL)
                if not more:
                    break
                page += 1
            page = 1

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
        if ru_datetime(deadline_text, MSK, require_time=True) is not None:
            evidence["kp_deadline"] = f"Окончание приема заявок {deadline_text}"
        if nmc is not None:
            evidence["nmc"] = f"НМЦ {price_text}"
        return LotCandidate(
            platform=self.name,
            external_id=external_id,
            url=f"{BASE}{href}",
            title=_text(link) or external_id,
            region=_REGION_RE.sub("", region) if region else None,
            nmc=nmc,
            currency="RUB" if nmc is not None and "₽" in (price_text or "") else None,
            kp_deadline=ru_datetime(deadline_text, MSK, require_time=True),
            procedure_type=_text(node.css_first(".search-results__type")),
            raw={"status": status, "section": _text(node.css_first(".search-results__section")),
                 "price_text": price_text or _text(node.css_first(".lot-item__nmc")),
                 "organizer_name": _text(customer.css_first("a")) if customer is not None else None,
                 "organizer_inn": inn.group(1) if inn else None},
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
            if nmc is None:  # a 0,00 placeholder: no NMC disclosed, its VAT label means nothing
                with_vat, currency = None, None
                evidence.pop("nmc", None)
            else:
                vat = _text(price_node.css_first(".lot-price__nds")) or ""
                with_vat = True if vat == "с НДС" else False if vat == "без НДС" else None
                cur = price_node.css_first('meta[itemprop="priceCurrency"]')
                currency = (cur.attributes.get("content") if cur is not None else None) or currency
                evidence["nmc"] = Evidence(_text(price_node) or "", source="card", url=url)

        customer_name, customer_inn = lot.customer_name, lot.customer_inn
        customer = tree.css_first(".customer-item")
        if customer is not None:  # name and INN from the same entity, never mixed with other parties
            customer_name = _text(customer.css_first(".customer-name"))
            inn = _INN_RE.search(_text(customer.css_first(".customer-inn")) or "")
            customer_inn = inn.group(1) if inn else None
            if customer_inn:
                evidence["customer_inn"] = Evidence(_text(customer) or "", source="card", url=url)
            else:
                evidence.pop("customer_inn", None)

        published = deadline = None
        for step in tree.css(".lot-steps__heading"):
            title = _text(step.css_first(".lot-steps__title"))
            desc = _text(step.css_first(".lot-steps__description"))
            if title == "Публикация извещения" and published is None:
                published = ru_datetime(desc, MSK)
            elif title == "Прием заявок" and deadline is None:
                deadline = ru_datetime(desc, MSK, require_time=True)
                if deadline is not None:
                    evidence["kp_deadline"] = Evidence(f"Прием заявок {desc}", source="card", url=url)

        payment = info.get("Условия оплаты")
        if payment:
            evidence["payment_text"] = Evidence(f"Условия оплаты: {payment}", source="card", url=url)
        delivery = _text(tree.css_first(".lot-delivery__text"))
        msp_only = next((True for k, v in info.items()
                         if not _PAYMENT_FIELD_RE.search(k) and msp_restriction(v)), lot.msp_only)

        docs = []
        seen: set[str] = set()
        for a in tree.css("a.lot-docs__file"):
            href = doc_url(a.attributes.get("href"), url)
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
    allowlist=ALLOWED_HOSTS,
    factory=lambda settings, client: RoseltorgSource(client),
    notes="ajax search per word (place=com), «Прием заявок» only; SSR card for items, VAT, payment, docs",
)
