"""ТЭК-Торг (tektorg.ru): open JSON listing `POST /api/getProcedures` plus the market card SSR.

Only the commercial sections are asked for: `market` (kim.tektorg.ru price requests and small
purchases, the КП channel) and `zakupki` (commercial ЗП procedures). 44-ФЗ and corporate 223-ФЗ
sections duplicate ЕИС and are not requested.

Quirks (live, 2026-11-27): `limit` above 50 returns 422; `currentPage` is ignored and there is no
status filter, so each (word, section) is one newest-50 window. Words under three characters
return an empty envelope. An honest empty answer has no `data`/`total` at all.

Listing gives customer, INN/KPP, НМЦ (`sumPrice`, «НМЦ не установлена» = hidden), deadline
(`dateEndRegistration`), ОКПД2 codes and `smallBiz`. Items are not in the listing; ОКПД2 codes are
classification, kept in `raw["okpd2"]`, never turned into items. Card document links are kept only
when https on an allowlisted host. The market card
(`www.tektorg.ru/market/procedures/<id>`, JSON in `__NEXT_DATA__`) adds payment terms, delivery
place and the documents (downloadable without login from api.tektorg.ru/open-api).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from decimal import Decimal, InvalidOperation

from tenacity.wait import wait_base

from mprobot.core.models import DocRef, Evidence, LotCandidate, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_get_capped, retrying_request_capped
from mprobot.sources.platforms._shared import allowed_url, aware, clean, money, size_hint, usable_queries

LISTING_URL = "https://www.tektorg.ru/api/getProcedures"
CARD_URL = "https://www.tektorg.ru/market/procedures/{id}"
SECTIONS: tuple[str, ...] = ("market", "zakupki")
ALLOWLIST = frozenset({"www.tektorg.ru", "api.tektorg.ru"})
PAGE_LIMIT = 50  # 100 -> 422 since 2026-11
MAX_BYTES = 5_000_000
_HEADERS = {
    "Accept": "application/json",
    "Origin": "https://www.tektorg.ru",
    "Referer": "https://www.tektorg.ru/procedures",
}
ACCEPTING = "Приём заявок"
# Known non-accepting statuses are skipped; anything else is a row error (format drift).
_SKIP_STATUSES = frozenset({"Работа комиссии", "Архив", "Отменён"})
_NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def _price(raw: object) -> Decimal | None:
    if not isinstance(raw, str) or "₽" not in raw:
        return None
    try:
        value = Decimal(raw.replace("₽", "").replace(" ", "").strip())
    except InvalidOperation as exc:
        raise ValueError(f"unparseable price {raw!r}") from exc
    return money(value)


class TektorgSource(BaseSource):
    name = "tektorg"
    supports_card = True

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None) -> None:
        self.client = client
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait

    async def _window(self, query: str, section: str) -> bytes:
        body = {"params": {"sectionsCodes": [section], "name": query, "limit": PAGE_LIMIT, "currentPage": 1}}
        return await retrying_request_capped(
            self.client, "POST", LISTING_URL, max_bytes=MAX_BYTES, limiter=self.limiter, wait=self.wait,
            json=body, headers=_HEADERS,
        )

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        start = int(cursor.get("i", 0)) if cursor else 0
        if start >= len(self.queries):
            start = 0
        page_no = 0
        for index in range(start, len(self.queries)):
            for section in SECTIONS:
                page_no += 1
                payload = await self._window(self.queries[index], section)
                last = section == SECTIONS[-1]
                nxt = ({"i": index + 1} if index + 1 < len(self.queries) else {"i": 0}) if last else None
                yield SourcePage(payload=payload, page_number=page_no, next_cursor=nxt, url=LISTING_URL)

    def parse(self, page: SourcePage) -> ParsedLots:
        try:
            env = json.loads(page.payload)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ParseDriftError("tektorg: response is not JSON") from exc
        if not isinstance(env, dict) or "currentPage" not in env or "limitPage" not in env:
            raise ParseDriftError("tektorg: response is not the getProcedures envelope")
        data = env.get("data")
        if not data:
            if isinstance(env.get("total"), int) and env["total"] > 0:
                raise ParseDriftError(f"tektorg: total {env['total']} but empty data")
            return ParsedLots()
        if not isinstance(data, list):
            raise ParseDriftError("tektorg: data is not a list")
        return self.parse_rows(data, self._lot)

    def _lot(self, row: dict) -> LotCandidate | None:
        status = row.get("statusName")
        if status in _SKIP_STATUSES:
            return None
        if status != ACCEPTING:
            raise ValueError(f"unknown status {status!r}")
        section = row.get("sectionAlias")
        if section not in SECTIONS:
            return None  # a non-commercial section leaked in: ЕИС or sale, not ours
        ext = str(row["id"])
        title = clean(row.get("title"))
        if not title:
            raise ValueError(f"lot {ext} has no title")
        url = CARD_URL.format(id=ext) if section == "market" else row["etpLink"]
        dates = row.get("dates") or {}
        deadline_raw = dates.get("dateEndRegistration")
        published_raw = dates.get("datePublished")
        nmc = _price(row.get("sumPrice"))
        # ОКПД2 is a classification of the procedure, not its positions: kept in raw, no synthetic items
        okpd2 = [code["code"] for code in row.get("okpd2") or [] if isinstance(code, dict) and code.get("code")]
        evidence: dict[str, str] = {}
        if row.get("sumPrice"):
            evidence["nmc"] = row["sumPrice"]
        if deadline_raw:
            evidence["kp_deadline"] = deadline_raw
        if row.get("smallBiz") is not None:
            evidence["msp_only"] = f"smallBiz={str(row['smallBiz']).lower()}"
        smallbiz = row.get("smallBiz")
        return LotCandidate(
            platform=self.name,
            external_id=ext,
            url=url,
            title=title,
            customer_name=clean(row.get("organizerName")),
            customer_inn=clean(row.get("inn")),
            nmc=nmc,
            currency="RUB" if nmc is not None else None,
            published_at=aware(published_raw, "datePublished") if published_raw else None,
            kp_deadline=aware(deadline_raw, "dateEndRegistration") if deadline_raw else None,
            procedure_type=clean(row.get("typeName")),
            msp_only=smallbiz if isinstance(smallbiz, bool) else None,
            raw={"section": section, "okpd2": okpd2, "registry_number": row.get("registryNumber"),
                 "kpp": row.get("kpp"),
                 "etp_link": row.get("etpLink"), "status": status, "listing": row},
            evidence=evidence,
        )

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        if lot.raw.get("section") != "market":
            return lot  # zakupki cards live in an SPA without SSR data
        url = CARD_URL.format(id=lot.external_id)
        html = (await retrying_get_capped(self.client, url, max_bytes=MAX_BYTES, limiter=self.limiter,
                                          wait=self.wait)).decode("utf-8", errors="replace")
        m = _NEXT_RE.search(html)
        if m is None:
            raise ParseDriftError(f"tektorg card {lot.external_id}: no __NEXT_DATA__")
        item = json.loads(m.group(1))["props"]["pageProps"]["procedureItem"]
        lots = item.get("lots") or []
        place = (lots[0].get("deliveryPlace") or {}) if lots else {}
        payment = clean(place.get("term"))
        address = clean(place.get("address"))
        days = place.get("daysFromContractSign")
        delivery = address
        if address and isinstance(days, int):
            delivery = f"{address}; срок: {days} дн. с момента заключения договора"
        docs = []
        for d in list(item.get("documents") or []) + [d for lt in lots for d in lt.get("documents") or []]:
            link = allowed_url(d.get("httpLink"), url, ALLOWLIST)
            if link and d.get("filename"):
                docs.append(DocRef(name=d["filename"], url=link, size_hint=size_hint(d.get("size"))))
        evidence = dict(lot.evidence)
        if payment:
            evidence["payment_text"] = Evidence(quote=payment, source="card", url=url)
        if delivery:
            evidence["delivery_text"] = Evidence(quote=delivery, source="card", url=url)
        raw = {**lot.raw, "contact": {"person": item.get("contactPerson"), "email": item.get("contactEmail"),
                                      "phone": item.get("contactPhone")}}
        return replace(
            lot,
            payment_text=payment or lot.payment_text,
            delivery_text=delivery or lot.delivery_text,
            region=clean(place.get("region")) or lot.region,
            docs=docs or lot.docs,
            raw=raw,
            evidence=evidence,
        )


DESCRIPTOR = SourceDescriptor(
    id="tektorg",
    title="ТЭК-Торг (коммерческие закупки)",
    transport="direct",
    allowlist=ALLOWLIST,
    factory=lambda settings, client: TektorgSource(client, limiter=RateLimiter(1.0)),
    notes="getProcedures limit<=50; sections market+zakupki; market card SSR",
)
