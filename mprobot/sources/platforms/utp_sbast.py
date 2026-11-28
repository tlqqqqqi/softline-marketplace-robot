"""Сбербанк-АСТ УТП (utp.sberbank-ast.ru): one open Elasticsearch listing, no login; СберB2B rows get a card.

`POST /Main/SearchQuery/UnitedPurchaseListNew` takes a form with an `xmlData` search expression and
answers a two-layer envelope: `{"result": "success", "data": {"Data": {"data": "<ES JSON string>"}}}`.
`result == "error"` is a server refusal (e.g. window too large) and carries a message string.

The feed mixes sections in one newest-first window: 44-ФЗ mirrors (skipped, they duplicate ЕИС),
223-ФЗ and corporate sections, commercial customers, sales and privatisation (skipped) and СберB2B
requests (`SourceTerm == "SberB2B"`, uuid `_id`, links to sberb2b.ru). СберB2B rows stay in this one
plugin but are tagged `raw["feed"] = "sberb2b"` and their procedure type is prefixed «СберB2B: ».

Listing fields: title, customer (no INN), amount (0 = hidden; VAT not stated), currency, dates as
MSK «dd.mm.yyyy HH:MM», procedure type, IsSMP, region. No positions in the listing.

Card phase: only СберB2B rows (`card_needed`); a УТП row is returned unchanged without a request. The card is the
need JSON embedded in sberb2b.ru/needs/<uuid> plus its goods API (see `_sberb2b`): ИНН, positions with qty and
price with VAT, НМЦ, payment and interaction terms, deliveries, attachments; the listing's customer name,
publication time and IsSMP are kept (a МСП-only flag on either side wins). Goods cut short (page cap, an empty
page before the stated total) or not read at all (API error: the need's summary line stands in) set
`raw["goods_incomplete"]`, so C5 cannot pass and no automatic КП is built.
sberb2b.ru requests go at most one per `SBERB2B_INTERVAL` seconds.
`fetch_need(number|uuid)` reads a need without a listing row (the retro ingest).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from tenacity.wait import wait_base

from mprobot.core.models import Evidence, LotCandidate, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.sources.base import (
    BaseSource,
    ParsedLots,
    ParseDriftError,
    RateLimitError,
    SourceDescriptor,
    SourceError,
)
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_request_capped
from mprobot.sources.platforms import _sberb2b as sb
from mprobot.sources.platforms._shared import MSK, clean, money, usable_queries

logger = logging.getLogger(__name__)

SEARCH_URL = "https://utp.sberbank-ast.ru/Main/SearchQuery/UnitedPurchaseListNew"
_REFERER = "https://utp.sberbank-ast.ru/Main/List/UnitedPurchaseListNew"
ALLOWLIST = frozenset({"utp.sberbank-ast.ru", "sberb2b.ru"})
# Hosts a lot link may point to (not called by us).
LINK_HOSTS = frozenset({"utp.sberbank-ast.ru", "www.sberbank-ast.ru", "44.sberbank-ast.ru", "sberb2b.ru"})
PAGE_SIZE = 100
MAX_BYTES = 3_000_000
_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Referer": _REFERER}
_DATE_FORMAT = "%d.%m.%Y %H:%M"
SBERB2B_INTERVAL = 2.0  # seconds between sberb2b.ru requests (polite)
CARD_MAX_BYTES = 2_000_000
_CARD_HEADERS = {"Accept": "text/html,application/xhtml+xml"}
_GOODS_HEADERS = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}

_FIELDS = (
    "TradeSectionId", "purchAmount", "purchCurrency", "purchCodeTerm", "purchCode", "PurchaseTypeName",
    "purchStateName", "BidStatusName", "OrgName", "SourceTerm", "PublicDate", "RequestDate",
    "RequestStartDate", "RequestAcceptDate", "EndDate", "CreateRequestHrefTerm", "CreateRequestAlowed",
    "purchName", "BidName", "SourceHrefTerm", "objectHrefTerm", "needPayment", "IsSMP", "isIncrease",
    "IntegratorCode", "IntegratorCodeTerm", "PurchaseTypeType", "ESG", "purchType", "RegionName",
    "CustomerFullName", "purchDescription",
)
_EMPTY_TERMS = ("PurchaseStageTerm", "SourceTerm", "RegionNameTerm", "PurchaseWayTerm", "BranchNameTerm",
                "IsSMPTerm", "purchCurrency")

SBERB2B = "SberB2B"
_SKIP_SECTIONS = frozenset({
    "Госзакупки по 44-ФЗ",
    "Приватизация, аренда и продажа прав",
    "Продажа имущества (предприятия) банкротов",
    "Реализация имущества",
})
_PURCHASE_SECTIONS = frozenset({
    SBERB2B,
    "Закупки по 223-ФЗ",
    "Торги коммерческих заказчиков",
    "Закупки Центрального банка Российской Федерации",
    "Закупки АО «Почта России»",
    "Закупки ПАО Транснефть и ОСТ",
    'Закупки ГК "Росатом"',
    "Торги нефтегазовой отрасли, инженерного обеспечения и электроэнергетики",
    "Закупки в строительной, промышленной и инфраструктурной отраслях по 223-ФЗ и ГК РФ",
    "Закупки и продажи",
    "Закупки ПАО Сбербанк",
})
_ACCEPTING = frozenset({"Подача заявок", "Прием заявок", "Опубликован(-а)"})
_CLOSED = frozenset({"В процессе проведения", "Работа комиссии", "Заключение контракта", "Не состоялась",
                     "Завершено", "Завершен(-а)", "Не состоялся(-ась)", "Отменено", "Отменен(-а)",
                     "Отменена", "Состоялся(-ась)", "Состоялась"})


def _purchase_like(section: object) -> bool:
    """A section renamed or added by the platform is kept when it still reads as a purchase section."""
    text = str(section or "").lower()
    return ("закуп" in text or "торг" in text) and "продаж" not in text.replace("закупки и продажи", "")


class ServerRefused(SourceError):
    """HTTP 200, but УТП refused to run this search expression."""


def build_xml(query: str, *, size: int = PAGE_SIZE) -> str:
    terms = "".join(f"<{t}><value></value><visiblepart></visiblepart></{t}>" for t in _EMPTY_TERMS)
    fields = "".join(f"<field>{f}</field>" for f in _FIELDS)
    ranges = "".join(f"<{r}><minvalue></minvalue><maxvalue></maxvalue></{r}>" for r in (
        "purchAmount", "PublicDate", "RequestStartDate", "RequestDate", "AuctionBeginDate"))
    return (
        "<elasticrequest><filters>"
        f"<mainSearchBar><value>{escape(query)}</value><type>best_fields</type>"
        "<minimum_should_match>100%</minimum_should_match></mainSearchBar>"
        f"{ranges}{terms}"
        "<statistic><totalProc></totalProc><TotalSum></TotalSum><DistinctOrgs></DistinctOrgs></statistic>"
        f"</filters><fields>{fields}</fields>"
        "<sort><value>PublicDate</value><direction></direction></sort><aggregations></aggregations>"
        f"<size>{size}</size><from>0</from></elasticrequest>"
    )


def _hits(payload: bytes) -> list:
    try:
        env = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ParseDriftError("utp_sbast: response is not JSON") from exc
    if not isinstance(env, dict) or not isinstance(env.get("result"), str):
        raise ParseDriftError("utp_sbast: envelope has no 'result'")
    if env["result"] == "error":
        raise ServerRefused(f"utp_sbast: server refused the query: {env.get('data')!r}")
    if env["result"] != "success":
        raise ParseDriftError(f"utp_sbast: unknown result {env['result']!r}")
    try:
        es = json.loads(env["data"]["Data"]["data"], parse_float=Decimal)
        hits_node = es["hits"]
        hits = hits_node["hits"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ParseDriftError("utp_sbast: envelope is not the Elasticsearch shape") from exc
    if es.get("timed_out") or (es.get("_shards") or {}).get("failed"):
        raise SourceError("utp_sbast: Elasticsearch answered partially")
    if not isinstance(hits, list):
        raise ParseDriftError("utp_sbast: hits.hits is not a list")
    if not hits:
        total = hits_node.get("total")
        value = total.get("value") if isinstance(total, dict) else total
        if not isinstance(value, int) or value > 0:
            raise ParseDriftError(f"utp_sbast: total {value!r} but no hits")
    return hits


def _dt(raw: object, field: str) -> datetime:
    if not isinstance(raw, str):
        raise ValueError(f"{field} is not a string: {raw!r}")
    return datetime.strptime(raw.strip(), _DATE_FORMAT).replace(tzinfo=MSK)


def _url(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"objectHrefTerm is not a string: {raw!r}")
    parts = urlsplit(raw)
    if parts.scheme != "https" or parts.hostname not in LINK_HOSTS or parts.username or parts.port:
        raise ValueError(f"untrusted lot link {raw!r}")
    return raw


def _amount(raw: object) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, Decimal)):
        raise ValueError(f"purchAmount is not a number: {raw!r}")
    return money(Decimal(raw).quantize(Decimal("0.01")))


def _customer(raw: object) -> str | None:
    if isinstance(raw, list):
        names = [n.strip() for n in raw if isinstance(n, str) and n.strip()]
        return "; ".join(dict.fromkeys(names)) or None
    return clean(raw)


def _msp(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if raw in (0, 1):
        return bool(raw)
    return None


class UtpSbastSource(BaseSource):
    name = "utp_sbast"
    supports_card = True
    parser_version = 2

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None,
                 card_limiter: RateLimiter | None = None) -> None:
        self.client = client
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait
        self.card_limiter = card_limiter

    # ------------------------------------------------------------ СберB2B card

    def card_needed(self, lot: LotCandidate) -> bool:
        return (lot.raw or {}).get("feed") == "sberb2b"

    async def _get(self, url: str, headers: dict, **kwargs) -> bytes:
        return await retrying_request_capped(
            self.client, "GET", url, max_bytes=CARD_MAX_BYTES, limiter=self.card_limiter, wait=self.wait,
            headers=headers, **kwargs,
        )

    async def _goods(self, need: dict, referer: str) -> tuple[list[dict] | None, str | None, int | None]:
        """(goods rows, error, total when the list was cut short). Rows = None when the API did not answer usably.

        Pages are read until `total` rows are in, or - total not stated - while a page comes back full, up to
        GOODS_MAX_PAGES. A 429 is not swallowed: it reaches the collector's backoff."""
        nc = need.get("need_condition") if isinstance(need.get("need_condition"), dict) else {}
        nc_id = nc.get("id")
        if not isinstance(nc_id, str):
            return None, "need_condition.id missing", None
        try:
            sb.valid_ident(nc_id)
            rows: list[dict] = []
            total: int | None = None
            complete = False
            dropped = False  # a non-object entry (null) is a line never read: the list is incomplete
            for page in range(1, sb.GOODS_MAX_PAGES + 1):
                body = await self._get(sb.GOODS_URL.format(nc=nc_id), {**_GOODS_HEADERS, "Referer": referer},
                                       params={"page": page, "limit": sb.GOODS_LIMIT})
                data = json.loads(body)
                chunk, size = sb.goods_page(data)
                dropped = dropped or size > len(chunk)
                rows.extend(chunk)
                total = sb.goods_total(data) if sb.goods_total(data) is not None else total
                if total is not None and len(rows) >= total:
                    complete = True
                    break
                if not size:  # an empty page short of the advertised total leaves the list incomplete
                    complete = total is None
                    break
                if total is None and size < sb.GOODS_LIMIT:  # page length counts the null entries too
                    complete = True
                    break
            complete = complete and not dropped
            short = None if complete else (total if total is not None else -1)
            return rows, None, short
        except RateLimitError:
            raise
        except (SourceError, ValueError) as exc:
            logger.warning("sberb2b goods %s: %s", nc_id, exc)
            return None, f"{type(exc).__name__}: {exc}"[:300], None

    async def fetch_need(self, ident: str, *, retro: bool = False) -> LotCandidate:
        """A need by number or uuid, without a listing row."""
        url = sb.NEED_URL.format(ident=sb.valid_ident(ident))
        need = sb.need_from_html(await self._get(url, _CARD_HEADERS))
        goods, goods_error, short = await self._goods(need, url)
        lot = sb.lot_from_need(need, goods, platform=self.name)
        raw = dict(lot.raw)
        evidence = dict(lot.evidence)
        if goods_error:  # the need's summary line stands in for goods never read: not the whole purchase
            raw["goods_error"] = goods_error
            raw["goods_incomplete"] = True
            evidence["goods_incomplete"] = Evidence(
                quote="Позиции не прочитаны (ошибка API товаров), взята строка заявки", source="card", url=url)
        elif short is not None:  # the list is longer than the pages read: scoring sends the lot to the manager
            raw["goods_incomplete"] = True
            of = f" из {short}" if short >= 0 else " (всего не указано, последняя страница полная)"
            evidence["goods_incomplete"] = Evidence(
                quote=f"Позиции прочитаны не полностью: {len(goods or [])}{of}", source="card", url=url)
        if retro:
            raw["retro"] = True
        return replace(lot, raw=raw, evidence=evidence)

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        if not self.card_needed(lot):
            return lot
        card = await self.fetch_need(lot.external_id)
        if card.external_id != lot.external_id:
            raise ValueError(f"card {card.external_id} answered for {lot.external_id}")
        ptype = lot.procedure_type or "СберB2B"
        law = card.raw.get("law")
        return replace(
            card,
            url=lot.url,
            title=lot.title or card.title,
            customer_name=lot.customer_name or card.customer_name,
            region=lot.region,
            published_at=lot.published_at or card.published_at,
            kp_deadline=card.kp_deadline or lot.kp_deadline,
            nmc=card.nmc if card.nmc is not None else lot.nmc,
            nmc_with_vat=card.nmc_with_vat if card.nmc is not None else lot.nmc_with_vat,
            currency=card.currency if card.nmc is not None else lot.currency,
            procedure_type=f"{ptype}, {law}" if law and law not in ptype else ptype,
            msp_only=True if True in (lot.msp_only, card.msp_only) else (
                lot.msp_only if lot.msp_only is not None else card.msp_only),
            raw={**(lot.raw or {}), **card.raw},
            evidence={**lot.evidence, **card.evidence},
        )

    async def _window(self, query: str) -> bytes:
        form = {"xmlData": build_xml(query), "orgId": "", "buId": "0", "personId": "0", "buMainId": "0",
                "personMainId": "0"}
        return await retrying_request_capped(
            self.client, "POST", SEARCH_URL, max_bytes=MAX_BYTES, limiter=self.limiter, wait=self.wait,
            data=form, headers=_HEADERS,
        )

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        """One newest-first window per word; the cursor is the next word index, wrapping to 0."""
        start = int(cursor.get("i", 0)) if cursor else 0
        if not 0 <= start < len(self.queries):
            start = 0
        for index in range(start, len(self.queries)):
            payload = await self._window(self.queries[index])
            nxt = {"i": index + 1} if index + 1 < len(self.queries) else {"i": 0}
            yield SourcePage(payload=payload, page_number=index - start + 1, next_cursor=nxt, url=SEARCH_URL)

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(_hits(page.payload), self._lot)

    def _lot(self, hit: dict) -> LotCandidate | None:
        src = hit.get("_source")
        if not isinstance(src, dict):
            raise ValueError("hit has no _source")
        section = src.get("SourceTerm")
        if section in _SKIP_SECTIONS or src.get("isIncrease") in (True, 1):
            return None  # ЕИС mirror or a sale
        if section not in _PURCHASE_SECTIONS and not _purchase_like(section):
            return None  # a section that is not a purchase (sales, leases): nothing to answer with a КП
        status = src.get("purchStateName")
        if status not in _ACCEPTING:
            if status not in _CLOSED:
                logger.info("utp_sbast: status %r treated as closed", status)
            return None  # only lots still taking bids matter; the section and status lists drift over time
        ext = hit.get("_id")
        if not isinstance(ext, str) or not ext:
            raise ValueError("hit has no _id")
        title = clean(src.get("purchName")) or clean(src.get("BidName"))
        if not title:
            raise ValueError(f"lot {ext} has no title")
        currency = clean(src.get("purchCurrency"))
        nmc = _amount(src.get("purchAmount"))
        if currency != "RUB":
            nmc = None
        feed = "sberb2b" if section == SBERB2B else "utp"
        ptype = clean(src.get("PurchaseTypeName"))
        if feed == "sberb2b":
            ptype = f"СберB2B: {ptype}" if ptype else "СберB2B"
        evidence: dict[str, str] = {}
        if src.get("RequestDate"):
            evidence["kp_deadline"] = src["RequestDate"]
        if nmc is not None:
            evidence["nmc"] = f"{src['purchAmount']} {currency}"
        raw_listing = json.loads(json.dumps(hit, default=str))  # Decimal -> str for JSONB
        return LotCandidate(
            platform=self.name,
            external_id=ext,
            url=_url(src.get("objectHrefTerm")),
            title=title,
            customer_name=_customer(src.get("CustomerFullName")) or clean(src.get("OrgName")),
            region=clean(src.get("RegionName")),
            nmc=nmc,
            currency="RUB" if nmc is not None else None,
            published_at=_dt(src.get("PublicDate"), "PublicDate"),
            kp_deadline=None if src.get("RequestDate") in (None, "") else _dt(src["RequestDate"], "RequestDate"),
            procedure_type=ptype,
            msp_only=_msp(src.get("IsSMP")),
            raw={"feed": feed, "feed_title": "СберB2B" if feed == "sberb2b" else "Сбербанк-АСТ УТП",
                 "section": section, "status": status, "purch_code": src.get("purchCode"),
                 "notice_number": src.get("IntegratorCode"), "listing": raw_listing},
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="utp_sbast",
    title="Сбербанк-АСТ УТП (+ СберB2B)",
    transport="ru",
    allowlist=ALLOWLIST,
    factory=lambda settings, client: UtpSbastSource(client, limiter=RateLimiter(1.0),
                                                    card_limiter=RateLimiter(1 / SBERB2B_INTERVAL)),
    notes="UnitedPurchaseListNew ES feed, newest 100 per word; 44-ФЗ and sales skipped; СберB2B rows tagged and "
          "read from the sberb2b.ru card (ИНН, positions, payment, interaction)",
)
