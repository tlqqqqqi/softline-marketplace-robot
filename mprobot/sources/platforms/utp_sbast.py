"""Сбербанк-АСТ УТП (utp.sberbank-ast.ru): one open Elasticsearch listing, no login, no card phase.

`POST /Main/SearchQuery/UnitedPurchaseListNew` takes a form with an `xmlData` search expression and
answers a two-layer envelope: `{"result": "success", "data": {"Data": {"data": "<ES JSON string>"}}}`.
`result == "error"` is a server refusal (e.g. window too large) and carries a message string.

The feed mixes sections in one newest-first window: 44-ФЗ mirrors (skipped, they duplicate ЕИС),
223-ФЗ and corporate sections, commercial customers, sales and privatisation (skipped) and СберB2B
requests (`SourceTerm == "SberB2B"`, uuid `_id`, links to sberb2b.ru). СберB2B rows stay in this one
plugin but are tagged `raw["feed"] = "sberb2b"` and their procedure type is prefixed «СберB2B: ».

Listing fields: title, customer (no INN), amount (0 = hidden; VAT not stated), currency, dates as
MSK «dd.mm.yyyy HH:MM», procedure type, IsSMP, region. No positions in the listing.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from tenacity.wait import wait_base

from mprobot.core.models import LotCandidate, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor, SourceError
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_request_capped
from mprobot.sources.platforms._shared import MSK, clean, money, usable_queries

logger = logging.getLogger(__name__)

SEARCH_URL = "https://utp.sberbank-ast.ru/Main/SearchQuery/UnitedPurchaseListNew"
_REFERER = "https://utp.sberbank-ast.ru/Main/List/UnitedPurchaseListNew"
ALLOWLIST = frozenset({"utp.sberbank-ast.ru"})
# Hosts a lot link may point to (not called by us).
LINK_HOSTS = frozenset({"utp.sberbank-ast.ru", "www.sberbank-ast.ru", "44.sberbank-ast.ru", "sberb2b.ru"})
PAGE_SIZE = 100
MAX_BYTES = 3_000_000
_HEADERS = {"X-Requested-With": "XMLHttpRequest", "Referer": _REFERER}
_DATE_FORMAT = "%d.%m.%Y %H:%M"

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

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None) -> None:
        self.client = client
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait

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
    factory=lambda settings, client: UtpSbastSource(client, limiter=RateLimiter(1.0)),
    notes="UnitedPurchaseListNew ES feed, newest 100 per word; 44-ФЗ and sales skipped; СберB2B rows tagged",
)
