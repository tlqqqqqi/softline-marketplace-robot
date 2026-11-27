"""Закупки360 (zakupki360.ru): an aggregator; software category pages behind a JS wall.

The wall: without its JS challenge the site answers every page with a 123-byte stub. A real
browser engine that runs the challenge gets an httpOnly cookie `openmagic` (about 12-15 minutes of
life), and that cookie alone unlocks plain HTTP. So each run opens one headless Chromium
(`mprobot.sources.browser`), waits for the cookie, closes the browser, and only then fetches the
pages with httpx and `Cookie: openmagic=<value>`. The cookie step is injected (`CookieSolver`), so
the run logic and parsing are tested without a browser.

robots.txt forbids `/search` and `?query=`, so there is no keyword search: the unit is a category
(`/category/<slug>?page=N`, allowed), and we read the software ones. Each page carries Angular
TransferState: `<script id="ng-state">` JSON whose `search` field is base64 of the backend answer
`{"orders": [40], "ordersCount", "pageNumber" (0-based), "pageSize"}`, newest first.

An order gives: title (with highlight markup), customers, region, НМЦ («49 540 ₽», empty = not
disclosed), law, ЕИС number (or a regional shop's internal number), procedure type, source ЕТП,
publication date (date only, Moscow) and the deadline `orderEndingDate` (true UTC, «Z»; absent for
small-volume shop lots). No ИНН, no items, documents are paid.

This is the plugin that carries ЕИС mirrors (the RTS and Фабрикант plugins drop them). A 44-ФЗ
«PriceRequest» without a price is a request for price information (a separate ЕИС registry), the
closest thing to a КП request: it is named «Запрос цен». A run is a window of the newest pages per
category; there is no cursor (the upsert is idempotent).
"""

from __future__ import annotations

import base64
import binascii
import html
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

from tenacity.wait import wait_base

from mprobot.core.models import Evidence, LotCandidate, SourceCursor, SourcePage
from mprobot.core.text_parts import join_unique
from mprobot.sources.base import BaseSource, ParsedLots, ParseDriftError, SourceDescriptor
from mprobot.sources.browser import BROWSER_UA, BrowserError, Launcher, browser_session, new_page
from mprobot.sources.http import RateLimiter, SourceHttpClient, retrying_get_capped
from mprobot.sources.platforms._parsing import clean

logger = logging.getLogger(__name__)

BASE = "https://zakupki360.ru"
CATEGORY_URL = BASE + "/category/{category}"
TENDER_URL = BASE + "/tender/{id}"
ALLOWLIST = frozenset({"zakupki360.ru"})
CATEGORIES: tuple[str, ...] = (
    "svyaz/tendery-na-zakupku-programmnogo-obespecheniya",
    "svyaz/tendery-na-zashchita-informatsii",
)
MAX_PAGES = 3  # per category and run: the software category holds about 100 open lots
MAX_BYTES = 3_000_000
COOKIE_NAME = "openmagic"
# regional small-volume shops: their numbers are internal, never ЕИС notices
SHOP_PLATFORMS = frozenset({"zakupki-lenreg", "otc", "atmo-bashkortostana"})
MSK = timezone(timedelta(hours=3))

_NG_STATE_RE = re.compile(rb"""<script[^>]*\bid=["']ng-state["'][^>]*>(.*?)</script>""", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_PRICE_RE = re.compile(r"(\d+)(?:[.,](\d{2}))?")
_ID_RE = re.compile(r"[0-9]+")
_COOKIE_VALUE_RE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+")  # RFC 6265 cookie-octet

# solver() -> the `openmagic` cookie value (the real one runs a headless browser once).
CookieSolver = Callable[[], Awaitable[str]]


def decode_search(payload: bytes) -> dict:
    """Page HTML -> the decoded `search` object; every broken step is drift with its own message."""
    m = _NG_STATE_RE.search(payload)
    if m is None:
        raise ParseDriftError('zakupki360: no <script id="ng-state"> (the JS-wall stub or another page)')
    try:
        state = json.loads(m.group(1))
        raw = state["search"]
        search = json.loads(base64.b64decode(raw, validate=True))
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        raise ParseDriftError(f"zakupki360: ng-state search is unreadable: {type(exc).__name__}: {exc}") from exc
    if not isinstance(search, dict) or not isinstance(search.get("orders"), list):
        raise ParseDriftError("zakupki360: decoded search has no orders list")
    return search


def _price(raw: object) -> Decimal | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"price is not a string: {raw!r}")
    text = re.sub(r"\s", "", raw.replace("₽", ""))
    if not text:
        return None
    m = _PRICE_RE.fullmatch(text)
    if m is None:
        raise ValueError(f"unparseable price {raw!r}")
    value = Decimal(f"{m.group(1)}.{m.group(2) or '00'}")
    if value >= Decimal(10) ** 12:
        raise ValueError(f"price out of range {raw!r}")
    return value if value > 0 else None


def _published(raw: object) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"publishDate missing: {raw!r}")
    return datetime.strptime(raw.strip(), "%d.%m.%Y").replace(tzinfo=MSK)


def _deadline(raw: object) -> datetime | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValueError(f"orderEndingDate is not a string: {raw!r}")
    parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError(f"orderEndingDate has no offset: {raw!r}")
    return parsed.astimezone(UTC)


def _numbers(order: dict, platform: str | None) -> tuple[str | None, str | None]:
    """(ЕИС notice number, shop-internal number): exactly one of them is set when a number exists."""
    number = clean(order.get("orderNumber")) if isinstance(order.get("orderNumber"), str) else None
    if number is None:
        return None, None
    if platform not in SHOP_PLATFORMS and number.isascii() and number.isdigit() and len(number) in (11, 19):
        return number, None
    return None, number


class Zakupki360Source(BaseSource):
    name = "zakupki360"

    def __init__(self, client: SourceHttpClient | None, *, solver: CookieSolver | None = None,
                 categories: Sequence[str] = CATEGORIES, max_pages: int = MAX_PAGES,
                 limiter: RateLimiter | None = None, wait: wait_base | None = None) -> None:
        self.client = client
        self.solver = solver or BrowserCookieSolver(warm_url=CATEGORY_URL.format(category=categories[0]))
        self.categories = tuple(categories)
        self.max_pages = max_pages
        self.limiter = limiter
        self.wait = wait

    async def _get(self, category: str, index: int, cookie: str) -> bytes:
        return await retrying_get_capped(
            self.client, CATEGORY_URL.format(category=category), max_bytes=MAX_BYTES, limiter=self.limiter,
            wait=self.wait, headers={"User-Agent": BROWSER_UA, "Cookie": f"{COOKIE_NAME}={cookie}"},
            params=None if index == 1 else {"page": str(index)},
        )

    async def iter_pages(self, cursor: SourceCursor) -> AsyncIterator[SourcePage]:
        cookie = await self.solver()  # the browser is closed again when this returns
        n = 0
        for category in self.categories:
            for index in range(1, self.max_pages + 1):
                payload = await self._get(category, index, cookie)
                n += 1
                yield SourcePage(payload=payload, page_number=n, url=CATEGORY_URL.format(category=category))
                search = decode_search(payload)
                size = int(search.get("pageSize") or 40)
                total = int(search.get("ordersCount") or 0)
                if index * size >= total or len(search["orders"]) < size:
                    break

    def parse(self, page: SourcePage) -> ParsedLots:
        return self.parse_rows(decode_search(page.payload)["orders"], self._lot)

    def _lot(self, order: dict) -> LotCandidate:
        if not isinstance(order, dict):
            raise ValueError("order is not an object")
        ext = str(order.get("id", "")).strip()
        if isinstance(order.get("id"), bool) or not _ID_RE.fullmatch(ext):
            raise ValueError(f"order id is not a number: {order.get('id')!r}")
        title = clean(_TAG_RE.sub("", order.get("name") or ""))
        if not title:
            raise ValueError(f"order {ext} has no title")
        platform_node = order.get("platform") if isinstance(order.get("platform"), dict) else {}
        platform = clean(platform_node.get("code"))
        customers = [clean(c.get("fullName")) for c in order.get("customersList") or [] if isinstance(c, dict)]
        customers = [c for c in customers if c]
        region_node = order.get("region") if isinstance(order.get("region"), dict) else {}
        category_node = order.get("category") if isinstance(order.get("category"), dict) else {}
        law = clean(order.get("federalLawType"))
        tender_type = clean(order.get("tenderType"))
        nmc = _price(order.get("price"))
        eis, shop = _numbers(order, platform)
        price_request = law == "44-ФЗ" and tender_type == "PriceRequest" and nmc is None
        url = TENDER_URL.format(id=ext)
        evidence: dict[str, Evidence | str] = {}
        if clean(order.get("price")):
            evidence["nmc"] = Evidence(quote=clean(order["price"]), url=url)
        if order.get("orderEndingDate"):
            evidence["kp_deadline"] = Evidence(quote=str(order["orderEndingDate"]), url=url)
        return LotCandidate(
            platform=self.name,
            external_id=ext,
            url=url,
            title=html.unescape(title),
            customer_name=join_unique(customers, "; "),
            region=clean(region_node.get("name")),
            nmc=nmc,
            currency="RUB" if nmc is not None else None,
            published_at=_published(order.get("publishDate")),
            kp_deadline=_deadline(order.get("orderEndingDate")),
            procedure_type="Запрос цен" if price_request else clean(order.get("tenderTypeName")),
            raw={"law": law, "eis_number": eis, "shop_number": shop, "tender_type": tender_type,
                 "tender_type_name": clean(order.get("tenderTypeName")), "price_request": price_request,
                 "platform_code": platform, "platform_name": clean(platform_node.get("name")),
                 "etp_name": clean(order.get("etpName")), "category": clean(category_node.get("code")),
                 "days_left": order.get("daysLeft")},
            evidence=evidence,
        )


class BrowserCookieSolver:
    """The real `CookieSolver`: one headless Chromium, wait for `openmagic`, close the browser."""

    def __init__(self, *, warm_url: str = CATEGORY_URL.format(category=CATEGORIES[0]),
                 launcher: Launcher | None = None, cookie_wait_s: float = 25.0, poll_s: float = 0.25,
                 ceiling_s: float = 90.0) -> None:
        self.warm_url = warm_url
        self.launcher = launcher
        self.cookie_wait_s = cookie_wait_s
        self.poll_s = poll_s
        self.ceiling_s = ceiling_s

    async def __call__(self) -> str:
        async with browser_session(launcher=self.launcher, ceiling_s=self.ceiling_s) as browser:
            context, page = await new_page(browser, hide_webdriver=False)
            await page.goto(self.warm_url, wait_until="commit")
            deadline = time.monotonic() + self.cookie_wait_s
            while True:
                jar = await context.cookies()
                found = [c for c in jar if c.get("name") == COOKIE_NAME]
                if found:
                    value = found[0].get("value")
                    if not isinstance(value, str) or not _COOKIE_VALUE_RE.fullmatch(value):
                        raise BrowserError(f"zakupki360: {COOKIE_NAME} cookie value is not a safe token")
                    return value
                if time.monotonic() >= deadline:
                    names = sorted(str(c.get("name")) for c in jar)
                    raise BrowserError(f"zakupki360: no {COOKIE_NAME} cookie after the challenge (have {names})")
                await page.wait_for_timeout(self.poll_s * 1000)


DESCRIPTOR = SourceDescriptor(
    id="zakupki360",
    title="Закупки360 (категории ПО)",
    transport="direct",
    allowlist=ALLOWLIST,
    factory=lambda settings, client: Zakupki360Source(client, limiter=RateLimiter(0.5)),
    notes="headless Chromium passes the JS wall once per run for the openmagic cookie; httpx reads categories",
)
