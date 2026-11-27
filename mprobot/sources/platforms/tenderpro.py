"""Tender.Pro (www.tender.pro): commercial tenders, HTML listing + public card behind a PoW shield.

Listing: `GET /api/tenders/list` title search per word (`filtered=1&tender_name=<word>`, open
purchases only: `tender_type=90&tender_state=1&country=1`, `page` 0-based, 25 rows). robots.txt
lists these params in Clean-param, so a cached page could answer another query: every page must
echo our filters (`tender_type`, `tender_state`, `country`, `tender_name` inputs of the search
form) or the run fails as drift. A data row is a `<tr>` with `td.tender__id` and `td.tender__name`;
the empty answer is «Нет данных». Sales rows and invitation-only (`view_closed`, robots-disallowed)
rows are skipped.

Shield: a cold request gets HTTP 503 «Testing...» with a SHA-1 proof-of-work; the cookie
`res=<challenge><i>` is computed in pure Python (`mprobot.sources.shields.tenderpro`) and kept in
the client's jar. One solve and one retry; still 503 after that fails the run with
TenderproShieldError.

Fields: listing gives id, title, short company name, created date (day precision, 00:00 MSK),
deadline (MSK), procedure type. No prices, no INN, no region anywhere public. The card
(`/api/tender/<id>/view_public`) adds the organizer's full name, currency, delivery date, comment
and up to 10 positions (name, qty, unit). Its files link to a robots-disallowed page, so only their
names are kept (`raw["doc_names"]`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from selectolax.lexbor import LexborHTMLParser, LexborNode
from tenacity.wait import wait_base

from mprobot.core.models import Evidence, LotCandidate, LotItem, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor, TransportError
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_get_capped
from mprobot.sources.platforms._parsing import MSK, clean, ru_qty
from mprobot.sources.platforms._shared import MAX_PAGES_PER_WORD, budget_spent, next_word, start_of, usable_queries
from mprobot.sources.shields.tenderpro import TenderproShieldError, is_challenge, solve

HOST = "www.tender.pro"
BASE = f"https://{HOST}"
LISTING_URL = f"{BASE}/api/tenders/list"
CARD_URL = f"{BASE}/api/tender/{{id}}/view_public"
ALLOWLIST = frozenset({HOST})
MAX_BYTES = 5_000_000
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
_HEADERS = {"User-Agent": USER_AGENT, "Accept": "text/html"}
_FILTERS = {"tender_type": "90", "tender_state": "1", "country": "1", "filtered": "1"}
_ACCEPTING = "Открыта процедура"
_SKIP_STATUSES = frozenset({"Закрыт с победителем", "Закрыт без победителя", "Закрыта досрочно процедура"})
_CUSTOMER_ID_RE = re.compile(r"/api/company/([^/?#]+)/view")
_MONTHS = {m: i for i, m in enumerate(
    ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
     "ноября", "декабря"), start=1)}
_RU_DT_RE = re.compile(r"(\d{1,2})\s+([а-я]+)\s+(\d{4})\s+(\d{1,2}):(\d{2})")


def _text(node: LexborNode | None) -> str | None:
    return clean(node.text(separator=" ")) if node is not None else None


def _data_rows(tree: LexborHTMLParser) -> list[LexborNode]:
    return [r for r in tree.css("tr") if r.css_first("td.tender__id") and r.css_first("td.tender__name")]


def _no_data(tree: LexborHTMLParser) -> bool:
    return any(_text(cell) == "Нет данных" for cell in tree.css("tr > td[colspan]"))


def has_more(tree: LexborHTMLParser) -> bool:
    """The paginator (drawn twice) shows a page after the active one."""
    active = {_text(li) for li in tree.css("li.pagination__item.is-active")} - {None}
    numbers = [int(t) for li in tree.css("li.pagination__item") if (t := _text(li)) and t.isdigit()]
    if not active or not numbers:
        return False
    if len(active) > 1:
        raise ParseDriftError(f"tenderpro: paginator marks several active pages {sorted(active)}")
    return int(active.pop()) < max(numbers)


def echoed(tree: LexborHTMLParser) -> dict[str, str]:
    names = set(_FILTERS) | {"tender_name"}
    return {n.attributes["name"]: (n.attributes.get("value") or "") for n in tree.css("input")
            if n.attributes.get("name") in names}


def _msk(raw: str, fmt: str) -> datetime:
    return datetime.strptime(raw, fmt).replace(tzinfo=MSK).astimezone(UTC)


def _ru_text_datetime(raw: str) -> datetime | None:
    """'30 ноября 2026 17:00 MSK' -> aware UTC; anything else -> None."""
    m = _RU_DT_RE.search(raw)
    if not m or m.group(2) not in _MONTHS:
        return None
    day, month, year, hour, minute = m.groups()
    return datetime(int(year), _MONTHS[month], int(day), int(hour), int(minute), tzinfo=MSK).astimezone(UTC)


def _next_element(node: LexborNode) -> LexborNode | None:
    nxt = node.next
    while nxt is not None and (nxt.tag or "").startswith(("-", "_", "!")):
        nxt = nxt.next
    return nxt


class TenderproSource(BaseSource):
    name = "tenderpro"
    supports_card = True

    def __init__(self, client: SourceHttpClient | None, *, queries: Sequence[str] = SEARCH_QUERIES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None,
                 max_pages: int = MAX_PAGES_PER_WORD) -> None:
        self.client = client
        self.queries = usable_queries(queries)
        self.limiter = limiter
        self.wait = wait
        self.max_pages = max_pages
        self._solved = False

    # --- transport with the shield -------------------------------------------------------------

    async def _raw(self, url: str, params: dict | None) -> httpx.Response:
        if self.limiter is not None:
            await self.limiter.acquire()
        try:
            return await self.client.get(url, params=params, headers=_HEADERS)
        except httpx.HTTPError as exc:
            raise TransportError(f"GET {url} failed: {type(exc).__name__}: {exc}") from exc

    async def _get(self, url: str, params: dict | None = None) -> bytes:
        """One shielded GET: a cold client meets the challenge, solves it once and retries once."""
        fresh = False
        if not self._solved:
            response = await self._raw(url, params)
            if response.status_code == 200 and not is_challenge(response.content):
                if len(response.content) > MAX_BYTES:
                    raise TransportError(f"GET {url} exceeded max_bytes={MAX_BYTES}")
                return response.content
            if response.status_code == 503 and is_challenge(response.content):
                name, value = await asyncio.to_thread(solve, response.content)  # CPU-bound, ~0.2 s
                jar = getattr(self.client, "cookies", None)
                if jar is None:
                    raise TenderproShieldError("tenderpro: the client has no cookie jar for the shield cookie")
                jar.set(name, value, domain=HOST)
                self._solved = fresh = True
        try:
            return await retrying_get_capped(
                self.client, url, max_bytes=MAX_BYTES, limiter=self.limiter, wait=self.wait,
                attempts=2 if fresh else 3, params=params, headers=_HEADERS,
            )
        except TransportError as exc:
            if self._solved and "-> 503" in str(exc):
                self._solved = False  # the next run starts cold and solves a fresh challenge
                raise TenderproShieldError(
                    f"tenderpro: still 503 after one solve and one retry, shield not passed ({exc})"
                ) from exc
            raise

    # --- listing -------------------------------------------------------------------------------

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        start, page = start_of(cursor, len(self.queries))
        number = 0
        for index in range(start, len(self.queries)):
            word = self.queries[index]
            done = 0
            while True:
                params = {**_FILTERS, "tender_name": word, "page": str(page - 1)}
                body = await self._get(LISTING_URL, params)
                tree = LexborHTMLParser(body)
                echo = echoed(tree)
                for key in (*_FILTERS, "tender_name"):
                    if echo.get(key) != params[key]:
                        raise ParseDriftError(
                            f"tenderpro: page answers {key}={echo.get(key)!r}, {params[key]!r} was asked "
                            "(Clean-param cache or another query)"
                        )
                done += 1
                number += 1
                more = has_more(tree)
                nxt = {"i": index, "page": page + 1} if more else next_word(index, len(self.queries))
                yield SourcePage(payload=body, page_number=number, next_cursor=nxt, url=LISTING_URL)
                if not more:
                    break
                if budget_spent(done, self.max_pages):
                    return
                page += 1
            page = 1

    def parse(self, page: SourcePage) -> ParsedLots:
        tree = LexborHTMLParser(page.payload)
        rows = _data_rows(tree)
        if not rows:
            if _no_data(tree):
                return ParsedLots()
            raise ParseDriftError("tenderpro: no data rows and no «Нет данных» marker")
        parsed = self.parse_rows(rows, self._lot)
        if not parsed and not parsed.errors and all(self._is_sales(r) for r in rows):
            raise ParseDriftError(f"tenderpro: all {len(rows)} rows are from the sales section")
        return parsed

    @staticmethod
    def _is_sales(row: LexborNode) -> bool:
        img = row.css_first("td.tender__name img[alt]")
        return img is not None and "продаж" in (img.attributes.get("alt") or "").casefold()

    def _lot(self, row: LexborNode) -> LotCandidate | None:
        if self._is_sales(row):
            return None
        link = row.css_first("td.tender__name a")
        href = link.attributes.get("href") if link is not None else None
        if href and urlsplit(href).path.endswith("/view_closed"):
            return None  # invitation-only, robots-disallowed card
        status_img = row.css_first("td.tender__status img[title]")
        status = clean(status_img.attributes.get("title")) if status_img is not None else None
        if status in _SKIP_STATUSES:
            return None
        if status != _ACCEPTING:
            raise ValueError(f"unknown status {status!r}")
        ext = _text(row.css_first("td.tender__id"))
        if not ext or not ext.isdigit():
            raise ValueError(f"non-numeric tender id {ext!r}")
        raw_title = _text(link)
        if not raw_title:
            raise ValueError(f"tender {ext} has no title")
        title = re.sub(rf"\s*\(id\s?{re.escape(ext)}\)\s*$", "", raw_title, count=1)
        company = row.css_first("td.tender__company a")
        customer = _text(company)
        cells = row.css("td")
        created = _text(cells[2]) if len(cells) > 2 else None
        deadline = _text(row.css_first("td.tender__untill"))
        if not created or not deadline:
            raise ValueError(f"tender {ext} has no created/deadline cell")
        proc = row.css_first("td.tender__name img[alt]")
        customer_href = company.attributes.get("href") if company is not None else None
        cid = _CUSTOMER_ID_RE.search(customer_href or "")
        return LotCandidate(
            platform=self.name,
            external_id=ext,
            url=CARD_URL.format(id=ext),
            title=title,
            customer_name=customer,
            published_at=_msk(created, "%d.%m.%Y"),
            kp_deadline=_msk(deadline, "%d.%m.%Y %H:%M"),
            procedure_type=clean(proc.attributes.get("alt")) if proc is not None else None,
            raw={"title": raw_title, "created": created, "deadline": deadline, "status": status,
                 "customer_id": cid.group(1) if cid else None},
            evidence={"kp_deadline": f"Прием до: {deadline} (MSK)"},
        )

    # --- card ----------------------------------------------------------------------------------

    async def fetch_card(self, lot: LotCandidate) -> LotCandidate:
        return self.parse_card(lot, await self._get(CARD_URL.format(id=lot.external_id)))

    def parse_card(self, lot: LotCandidate, body: bytes) -> LotCandidate:
        tree = LexborHTMLParser(body)
        url = CARD_URL.format(id=lot.external_id)
        tags = [t for n in tree.css(".tag__item__title") if (t := _text(n))]
        if not tags:
            raise ParseDriftError(f"tenderpro card {lot.external_id}: no tag block")
        currency = deadline = delivery = None
        for tag in tags:
            if tag.startswith("Валюта конкурса:"):
                currency = clean(tag.split(":", 1)[1])
            elif tag.startswith("Прием заявок до:"):
                deadline = _ru_text_datetime(tag)
            elif tag.startswith("Поставка до:"):
                delivery = tag
        organizer = comment = None
        for label in tree.css("div.text_500"):
            text = _text(label)
            if text == "Организатор конкурса:":
                nxt = _next_element(label)
                if nxt is not None and nxt.tag == "a":
                    organizer = clean(nxt.attributes.get("title")) or _text(nxt)
            elif text == "Комментарий:":
                comment = _text(tree.css_first("div.tender-comment__wrapper"))
        items = self._card_items(tree)
        docs_block = tree.css_first("#tender_docs")
        doc_names = [t for a in docs_block.css("a") if (t := clean(a.attributes.get("title")) or _text(a))] \
            if docs_block is not None else []
        evidence = dict(lot.evidence)
        if items:
            evidence["items"] = Evidence(quote=f"Товары: {len(items)} поз. (публичная карточка, до 10)",
                                         source="card", url=url)
        if deadline is not None:
            quote = next(t for t in tags if t.startswith("Прием заявок до:"))
            evidence["kp_deadline"] = Evidence(quote=quote, source="card", url=url)
        if delivery:
            evidence["delivery_text"] = Evidence(quote=delivery, source="card", url=url)
        return dataclasses.replace(
            lot,
            customer_name=organizer or lot.customer_name,
            currency=currency or lot.currency,
            kp_deadline=deadline or lot.kp_deadline,
            delivery_text=delivery or lot.delivery_text,
            requirements_text=comment or lot.requirements_text,
            items=items or lot.items,
            raw={**lot.raw, "doc_names": doc_names, "tags": tags},
            evidence=evidence,
        )

    @staticmethod
    def _card_items(tree: LexborHTMLParser) -> tuple[LotItem, ...]:
        goods = tree.css_first("#tGoods")
        if goods is None:
            return ()
        items: list[LotItem] = []
        for row in goods.css("div.table-history-row"):
            classes = (row.attributes.get("class") or "").split()
            if "_caption" in classes or "_header" in classes:
                continue
            cols = row.css("div.table-history-col")
            if len(cols) < 4:
                continue
            name = _text(cols[1].css_first("p")) or _text(cols[1])
            if not name:
                continue
            items.append(LotItem(name=name, qty=ru_qty(_text(cols[2])), unit=_text(cols[3])))
        return tuple(items)


DESCRIPTOR = SourceDescriptor(
    id="tenderpro",
    title="Tender.Pro",
    transport="ru",
    allowlist=ALLOWLIST,
    factory=lambda settings, client: TenderproSource(client, limiter=RateLimiter(0.5)),
    notes="title search per word (echo-checked), public card for positions; SHA-1 PoW cookie solved in Python",
)
