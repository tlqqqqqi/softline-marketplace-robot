"""РТС-тендер (www.rts-tender.ru/poisk): the site's own search, driven in headless Chromium.

Why a browser: the page sits behind an «Anti-DDoS» JS shield, and the search
`POST /poisk/search/ajaxwithfullmodel` is signed client-side (`fotoken` over the body), so a replay
outside the page returns 400. The plugin opens one Chromium per run (`mprobot.sources.browser`),
types each word into `.search__text`, clicks `.search__btn` and keeps the response the click
caused: a server-rendered HTML fragment, newest 10 lots per word (`top=10`, part of the signed
body, cannot be raised).

The browser step is injected (`Searcher`), so parsing and the run logic are tested on captured
fragments without Chromium. All searches of a run happen inside one browser session that is
closed before the first page is yielded, so the browser never outlives the search step.

What a card carries (schema.org microdata plus a few blocks): title (`meta itemprop=name`), НМЦ
(`itemprop=price`, «0,00» = not disclosed), publication and deadline (`time itemprop=
availabilityStarts|Ends`, «dd.mm.yyyy HH:MM:SS +03:00»), section and procedure plates, the ЕТП and
its registration number, organiser and customer with ИНН/КПП and region, delivery address, and
the positions table (name, quantity, unit, ОКПД2).

Dedup: card ids whose base (before the first «-») is an 11- or 19-digit number are ЕИС notices
(44/223-ФЗ). They are skipped, like ЕИС duplicates on Фабрикант and ТЭК-Торг; the Закупки360
plugin carries ЕИС mirrors. What stays are the site's own commercial lots and small-volume
purchases (ЕАТ «Берёзка», 18-digit numbers), which nothing else here collects.

Cursor: {"i": index of the next word}; each run searches `WORDS_PER_RUN` words, so one run keeps
the browser up for about a minute.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation

from mprobot.core.models import Evidence, LotCandidate, LotItem, ProbeResult, SourceCursor, SourcePage
from mprobot.core.queries import SEARCH_QUERIES
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor
from mprobot.sources.browser import BrowserError, Launcher, browser_session, new_page
from mprobot.sources.platforms._parsing import clean, ru_qty
from mprobot.sources.platforms._shared import money, usable_queries

logger = logging.getLogger(__name__)

POISK_URL = "https://www.rts-tender.ru/poisk"
VIEW_URL = "https://www.rts-tender.ru/poisk/id/l{id}/"
SEARCH_ENDPOINT = "search/ajaxwithfullmodel"
ALLOWLIST = frozenset({"www.rts-tender.ru"})
WORDS_PER_RUN = 8
PROBE_QUERY = "программное обеспечение"
FAILED_WORDS_MAX_PCT = 30
MAX_RESPONSE_BYTES = 25_000_000
_EIS_ID_LENGTHS = frozenset({11, 19})

_ALLCOUNT_RE = re.compile(r'id="AllCount"[^>]*value="(\d+)"')
_CARD_RE = re.compile(r'<div class="cards"[^>]*>.*?(?=<div class="cards"[^>]*>|\Z)', re.S)
_ID_RE = re.compile(r'href="/poisk/id/l([\w-]+?)/?"')
_NAME_RE = re.compile(r'<meta itemprop="name"[^>]*\scontent="([^"]*)"')
_PRICE_RE = re.compile(r'itemprop="price"[^>]*\scontent="([^"]*)"[^>]*>(.*?)</div>', re.S)
_CURRENCY_RE = re.compile(r'itemprop="priceCurrency"[^>]*\scontent="([^"]*)"')
_START_RE = re.compile(r'<time[^>]*itemprop="availabilityStarts"[^>]*datetime="([^"]*)"')
_END_RE = re.compile(r'<time[^>]*itemprop="availabilityEnds"[^>]*datetime="([^"]*)"')
_STATUS_RE = re.compile(r'СТАТУС</div>\s*<div class="card-item__properties-desc">\s*([^<]+?)\s*</div>')
_PLATE_RE = re.compile(r'<div class="plate">(.*?)</div>', re.S)
_PLATE_ITEM_RE = re.compile(r'<span class="plate__item">(.*?)</span>\s*(?=<span class="plate__item">|$)', re.S)
_LINK_RE = re.compile(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)
_ABOUT_RE = re.compile(r'card-item__about">.*?>\s*Закупка №\s*([^<\s]+)\s*</a>', re.S)
_ORGANIZER_RE = re.compile(r'organization-title">ОРГАНИЗАТОР</div>(.*?)(?=organization-title">|\Z)', re.S)
_CUSTOMER_RE = re.compile(
    r'organization-title">ЗАКАЗЧИК</div>(.*?)(?=class="content-address"|organization-title">|\Z)', re.S)
_ORG_LINK_NAME_RE = re.compile(r'<a class="text--bold"[^>]*>(.*?)<span', re.S)
_BOLD_NAME_RE = re.compile(r'<span class="text--bold">(.*?)</span>', re.S)
_INN_RE = re.compile(r"<b>ИНН </b>\s*(\d{10}|\d{12})\b")
_KPP_RE = re.compile(r"<b>КПП </b>\s*(\d{9})\b")
_REGION_RE = re.compile(r'href="/poisk/region/[^"]*">([^<]+)</a>')
_AREA_RE = re.compile(r'<span itemprop="areaServed">(.*?)</span>', re.S)
_POSITION_SPLIT = '<tr class="card-table__position'
_POS_NAME_RE = re.compile(r'position-counter">[^<]*</td>\s*<td>(.*?)</td>', re.S)
_POS_OKPD2_RE = re.compile(r'okpd2-code">\s*([\d.]+)')
_POS_QTY_RE = re.compile(r"</table>\s*</td>\s*<td>([^<]*)</td>\s*<td>([^<]*)</td>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_DT_FORMAT = "%d.%m.%Y %H:%M:%S %z"

# searcher(words) -> [(word, fragment bytes | the exception that word failed with)], in order.
Searcher = Callable[[Sequence[str]], Awaitable[list[tuple[str, bytes | Exception]]]]


def is_search_response(url: str, post_data: str | None, query: str) -> bool:
    """The search answer caused by OUR word alone (not the default feed, a type-ahead call, or
    an OR of earlier words the page keeps as tags: «Kaspersky|Microsoft»)."""
    if SEARCH_ENDPOINT not in url or not query or not post_data:
        return False
    try:
        body = json.loads(post_data)
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("searchQuery") == query


def _text(fragment: str) -> str | None:
    return clean(_TAG_RE.sub(" ", fragment))


def _is_eis(raw_id: str) -> bool:
    base = raw_id.split("-", 1)[0]
    return base.isascii() and base.isdigit() and len(base) in _EIS_ID_LENGTHS


def _dt(raw: str | None, field: str) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = html.unescape(raw).strip()
    try:
        parsed = datetime.strptime(text, _DT_FORMAT)
    except ValueError as exc:
        raise ValueError(f"unparseable {field}: {text!r}") from exc
    return parsed


def _price(raw: str) -> Decimal | None:
    try:
        value = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise ValueError(f"unparseable price {raw!r}") from exc
    return money(value)


def _label(text: str | None) -> str | None:
    """«ЗАПРОС ЦЕН» -> «Запрос цен»; mixed-case labels are kept as they are."""
    if text and text.isupper():
        return text.capitalize()
    return text


def _items(card: str) -> tuple[LotItem, ...]:
    items = []
    for chunk in card.split(_POSITION_SPLIT)[1:]:
        name_m = _POS_NAME_RE.search(chunk)
        name = _text(name_m.group(1)) if name_m else None
        if not name:
            raise ValueError("position without a name")
        okpd2_m = _POS_OKPD2_RE.search(chunk)
        qty_m = _POS_QTY_RE.search(chunk)
        qty = ru_qty(clean(qty_m.group(1))) if qty_m else None
        unit = clean(qty_m.group(2)) if qty_m else None
        items.append(LotItem(name=name, qty=qty, unit=unit, okpd2=okpd2_m.group(1) if okpd2_m else None))
    return tuple(items)


def _plates(card: str) -> tuple[str | None, str | None, str | None, str | None]:
    """(section, procedure, etp name, etp url) from the plate row above the title."""
    m = _PLATE_RE.search(card)
    section = procedure = etp = etp_url = None
    if not m:
        return section, procedure, etp, etp_url
    for item in _PLATE_ITEM_RE.findall(m.group(1) + "\n"):
        if "status-important" in item:
            continue
        link = _LINK_RE.search(item)
        if link:
            etp, etp_url = _text(link.group(2)), html.unescape(link.group(1))
            continue
        text = _text(item)
        if text is None:
            continue
        if section is None:
            section = text
        else:
            procedure = text
    return section, procedure, etp, etp_url


class RtsTenderSource(BaseSource):
    name = "rts_tender"

    def __init__(self, searcher: Searcher, *, queries: Sequence[str] = SEARCH_QUERIES,
                 words_per_run: int = WORDS_PER_RUN) -> None:
        self.searcher = searcher
        self.queries = usable_queries(queries)
        self.words_per_run = words_per_run

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        if not self.queries:
            return
        start = int(cursor.get("i", 0)) if cursor else 0
        if not 0 <= start < len(self.queries):
            start = 0
        words = list(self.queries[start:start + self.words_per_run])
        end = start + len(words)
        nxt = {"i": end if end < len(self.queries) else 0}
        results = await self.searcher(words)  # the browser is closed again when this returns
        failed = [(word, res) for word, res in results if isinstance(res, Exception)]
        bodies = [(word, res) for word, res in results if not isinstance(res, Exception)]
        limit = max(1, len(words) * FAILED_WORDS_MAX_PCT // 100)
        if len(failed) > limit or not bodies:
            detail = "; ".join(f"{w!r}: {type(e).__name__}: {e}" for w, e in failed)[:500]
            raise BrowserError(f"rts_tender: {len(failed)} of {len(words)} words failed: {detail}")
        for word, exc in failed:
            logger.warning("rts_tender: word %r skipped: %s: %s", word, type(exc).__name__, exc)
        for n, (word, body) in enumerate(bodies, start=1):
            yield SourcePage(payload=body, page_number=n, next_cursor=nxt if n == len(bodies) else None,
                             url=f"{POISK_URL}#{word}")

    async def probe(self) -> ProbeResult:
        try:
            [(_, result)] = await self.searcher([PROBE_QUERY])
            if isinstance(result, Exception):
                raise result
            lots = self.parse(SourcePage(payload=result, page_number=1))
        except Exception as exc:  # noqa: BLE001 - a health check reports, never raises
            return ProbeResult(ok=False, detail=f"{type(exc).__name__}: {exc}")
        return ProbeResult(ok=True, detail=f"first word: {len(lots)} lots without ЕИС")

    def parse(self, page: SourcePage) -> ParsedLots:
        text = page.payload.decode("utf-8", errors="replace")
        count = _ALLCOUNT_RE.search(text)
        if count is None:
            raise ParseDriftError("rts_tender: no AllCount marker, not the search fragment (shield or error page)")
        cards = _CARD_RE.findall(text)
        if int(count.group(1)) > 0 and not cards:
            raise ParseDriftError(f"rts_tender: AllCount {count.group(1)} but no card blocks")
        return self.parse_rows(cards, self._lot)

    def _lot(self, card: str) -> LotCandidate | None:
        id_m = _ID_RE.search(card)
        if id_m is None:
            raise ValueError("card has no /poisk/id/l link")
        ext = id_m.group(1)
        if _is_eis(ext):
            return None  # an ЕИС notice: not this platform's own lot
        name_m = _NAME_RE.search(card)
        title = html.unescape(name_m.group(1)).strip() if name_m else ""
        if not title:
            raise ValueError(f"card {ext} has no title")
        status_m = _STATUS_RE.search(card)
        status = clean(status_m.group(1)) if status_m else None
        if not status:
            raise ValueError(f"card {ext} has no status block")
        price_m = _PRICE_RE.search(card)
        nmc = _price(price_m.group(1)) if price_m else None
        cur_m = _CURRENCY_RE.search(card)
        start_m, end_m = _START_RE.search(card), _END_RE.search(card)
        section, procedure, etp, etp_url = _plates(card)
        about = _ABOUT_RE.search(card)
        org = _ORGANIZER_RE.search(card)
        org_block = org.group(1) if org else ""
        org_name_m = _ORG_LINK_NAME_RE.search(org_block)
        org_inn = _INN_RE.search(org_block)
        cust = _CUSTOMER_RE.search(card)
        cust_block = cust.group(1) if cust else ""
        cust_name_m = _BOLD_NAME_RE.search(cust_block)
        cust_inn = _INN_RE.search(cust_block)
        region = _REGION_RE.search(cust_block)
        kpp = _KPP_RE.search(cust_block) or _KPP_RE.search(org_block)
        area = _AREA_RE.search(card)
        url = VIEW_URL.format(id=ext)
        evidence: dict[str, Evidence | str] = {}
        if price_m:
            evidence["nmc"] = Evidence(quote=_text(price_m.group(2)) or price_m.group(1), url=url)
        if end_m:
            evidence["kp_deadline"] = Evidence(quote=html.unescape(end_m.group(1)).strip(), url=url)
        return LotCandidate(
            platform=self.name,
            external_id=ext,
            url=url,
            title=title,
            customer_name=_text(cust_name_m.group(1)) if cust_name_m else None,
            customer_inn=cust_inn.group(1) if cust_inn else None,
            region=clean(region.group(1)) if region else None,
            nmc=nmc,
            currency=(clean(cur_m.group(1)) if cur_m else "RUB") if nmc is not None else None,
            published_at=_dt(start_m.group(1) if start_m else None, "published_at"),
            kp_deadline=_dt(end_m.group(1) if end_m else None, "kp_deadline"),
            procedure_type=_label(procedure),
            items=_items(card),
            delivery_text=_text(area.group(1)) if area else None,
            raw={"section": section, "etp": etp, "etp_url": etp_url,
                 "registration_number": about.group(1) if about else None,
                 "organizer_name": _text(org_name_m.group(1)) if org_name_m else None,
                 "organizer_inn": org_inn.group(1) if org_inn else None,
                 "kpp": kpp.group(1) if kpp else None, "status": status},
            evidence=evidence,
        )


class BrowserSearcher:
    """The real `Searcher`: one Chromium for all words of a run, closed before it returns."""

    def __init__(self, *, launcher: Launcher | None = None, shield_wait_s: float = 30.0,
                 search_wait_s: float = 45.0, pause_s: float = 2.0, max_bytes: int = MAX_RESPONSE_BYTES) -> None:
        self.launcher = launcher
        self.shield_wait_s = shield_wait_s
        self.search_wait_s = search_wait_s
        self.pause_s = pause_s
        self.max_bytes = max_bytes

    async def __call__(self, queries: Sequence[str]) -> list[tuple[str, bytes | Exception]]:
        results: list[tuple[str, bytes | Exception]] = []
        ceiling = 60.0 + self.shield_wait_s + len(queries) * (self.search_wait_s / 2 + self.pause_s)
        try:
            async with browser_session(launcher=self.launcher, ceiling_s=min(ceiling, 600.0)) as browser:
                _, page = await new_page(browser, timeout_s=self.search_wait_s)
                for n, query in enumerate(queries):
                    if n:
                        await asyncio.sleep(self.pause_s)
                    try:
                        # a fresh /poisk per word: the page keeps earlier words as tags and ORs them in
                        await self._open(page)
                        results.append((query, await self._search(page, query)))
                    except Exception as exc:  # noqa: BLE001 - one word failing is recorded, others go on
                        results.append((query, exc if isinstance(exc, BrowserError) else BrowserError(
                            f"search {query!r}: {type(exc).__name__}: {exc}")))
        except BrowserError as exc:
            if not results:
                raise
            logger.warning("rts_tender: browser session ended early: %s", exc)
        done = {q for q, _ in results}
        results += [(q, BrowserError("not searched: browser session ended")) for q in queries if q not in done]
        return results

    async def _open(self, page) -> None:
        await page.goto(POISK_URL, wait_until="domcontentloaded")
        waited = 0.0
        while "Anti-DDoS" in (await page.title()):
            if waited >= self.shield_wait_s:
                raise BrowserError(f"rts_tender: shield did not clear in {self.shield_wait_s:g}s")
            await page.wait_for_timeout(1000)
            waited += 1.0
        await page.wait_for_selector(".search__text")

    async def _search(self, page, query: str) -> bytes:
        box = await page.wait_for_selector(".search__text")
        await box.click()
        await box.fill(query)
        await page.wait_for_timeout(800)
        button = await page.query_selector(".search__btn")
        if button is None:
            raise BrowserError("rts_tender: search button not found")
        async with page.expect_response(
            lambda r: is_search_response(r.url, r.request.post_data, query) and not 300 <= r.status < 400,
            timeout=self.search_wait_s * 1000,
        ) as info:
            await button.click()
        response = await info.value
        if response.status != 200:
            raise BrowserError(f"rts_tender: search {query!r} answered HTTP {response.status}")
        body = await response.body()
        if len(body) >= self.max_bytes:
            raise BrowserError(f"rts_tender: search {query!r} answer is {len(body)} bytes, over the cap")
        return body


DESCRIPTOR = SourceDescriptor(
    id="rts_tender",
    title="РТС-тендер (поиск, без ЕИС)",
    transport="direct",
    allowlist=ALLOWLIST,
    factory=lambda settings, client: RtsTenderSource(BrowserSearcher()),
    notes="headless Chromium runs the page's own signed search; newest 10 per word; ЕИС notices dropped",
)
