"""Закупки360: category pages (Angular ng-state) behind a JS wall; the browser cookie step is faked."""

import gzip
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import SourcePage
from mprobot.sources.base import ParseDriftError, TransportError
from mprobot.sources.browser import BrowserError
from mprobot.sources.platforms.zakupki360 import (
    CATEGORIES,
    CATEGORY_URL,
    DESCRIPTOR,
    BrowserCookieSolver,
    Zakupki360Source,
)

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "zakupki360"
SOFTWARE = gzip.decompress((FIX / "software_p1.html.gz").read_bytes())
KANTS = gzip.decompress((FIX / "kantstovary_p1.html.gz").read_bytes())
STUB = b'<!doctype html><html><head><script src="/assets/runtime/boot.js"></script></head><body></body></html>'


def _page(payload: bytes) -> SourcePage:
    return SourcePage(payload=payload, page_number=1)


async def _cookie() -> str:
    return "tok3n"


def _src(client=None, **kw) -> Zakupki360Source:
    return Zakupki360Source(client, solver=kw.pop("solver", _cookie), wait=wait_none(), **kw)


def _by_id(payload: bytes) -> dict:
    return {lot.external_id: lot for lot in _src().parse(_page(payload))}


def test_software_page_parses_all_forty_lots():
    lots = _src().parse(_page(SOFTWARE))
    assert len(lots) == 40 and lots.errors == 0
    for lot in lots:
        assert lot.platform == "zakupki360"
        assert lot.url == f"https://zakupki360.ru/tender/{lot.external_id}"
        assert lot.title and "<" not in lot.title
        assert lot.published_at is not None and lot.customer_inn is None
        assert lot.raw["law"] in {"44-ФЗ", "223-ФЗ"} and lot.raw["eis_number"]


def test_priced_quotation_every_field():
    lot = _by_id(SOFTWARE)["100348418"]
    assert lot.title == "Оказание услуг по продлению программного обеспечения «Kaspersky Endpoint Security»"
    assert lot.customer_name == "ИПОТЕЧНОЕ АГЕНТСТВО ЮГРЫ, АО"
    assert lot.region is None
    assert lot.nmc == Decimal("511780.00") and lot.currency == "RUB" and lot.nmc_with_vat is None
    assert lot.published_at == datetime(2026, 11, 25, 21, 0, tzinfo=UTC)  # 26.11 00:00 MSK
    assert lot.kp_deadline == datetime(2026, 12, 3, 5, 0, tzinfo=UTC)
    assert lot.procedure_type == "Запрос котировок"
    assert lot.items == () and lot.docs == ()
    assert lot.raw["law"] == "223-ФЗ" and lot.raw["eis_number"] == "32616625496"
    assert lot.raw["platform_code"] == "rts-tender" and lot.raw["tender_type"] == "PriceRequest"
    assert lot.raw["category"] == "svyaz/tendery-na-zakupku-programmnogo-obespecheniya"
    assert lot.raw["price_request"] is False
    assert lot.evidence["nmc"].quote == "511 780 ₽"
    assert lot.evidence["kp_deadline"].quote == "2026-12-03T05:00:00Z"


def test_unpriced_44fz_price_request_is_named_so_and_markup_is_stripped():
    lot = _by_id(SOFTWARE)["100376897"]
    assert lot.title.startswith("Закупка услуги по сопровождению компонентов программного обеспечения единой")
    assert lot.nmc is None and lot.currency is None
    assert lot.raw["price_request"] is True
    assert lot.procedure_type == "Запрос цен"


def test_small_purchase_without_deadline_and_with_region():
    lots = _by_id(SOFTWARE)
    lot = lots["100390458"]
    assert lot.kp_deadline is None
    assert lot.nmc == Decimal("25001.00")
    assert lot.procedure_type == "Иные способы"
    assert lots["100390999"].region == "Ростовская область"


def test_regional_shop_lot_keeps_its_internal_number():
    lot = _by_id(KANTS)["97784226"]
    assert lot.raw["platform_code"] == "zakupki-lenreg" and lot.raw["eis_number"] is None
    assert lot.raw["shop_number"] == "LRG284660-26LO"


def test_the_wall_stub_is_drift_not_an_empty_page():
    with pytest.raises(ParseDriftError, match="ng-state"):
        _src().parse(_page(STUB))


@respx.mock
async def test_run_solves_the_wall_once_and_walks_pages_with_the_cookie():
    calls = []

    async def solver() -> str:
        calls.append(1)
        return "tok3n"

    routes = []
    for cat in CATEGORIES:
        routes.append(respx.get(CATEGORY_URL.format(category=cat)).mock(
            return_value=httpx.Response(200, content=SOFTWARE)))
    async with httpx.AsyncClient() as client:
        src = _src(client, solver=solver, max_pages=2)
        pages = [p async for p in src.iter_pages({})]
    assert calls == [1]
    assert len(pages) == 2 * len(CATEGORIES)  # 105 lots = 3 pages, capped at 2
    for route in routes:
        assert route.call_count == 2
        first, second = route.calls
        assert first.request.headers["cookie"] == "openmagic=tok3n"
        assert "page" not in first.request.url.params and second.request.url.params["page"] == "2"
        assert "Mozilla" in first.request.headers["user-agent"]
    assert all(p.next_cursor is None for p in pages)


@respx.mock
async def test_a_short_category_stops_after_its_last_page():
    route = respx.get(CATEGORY_URL.format(category=CATEGORIES[0])).mock(
        return_value=httpx.Response(200, content=SOFTWARE))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, categories=CATEGORIES[:1], max_pages=10).iter_pages({})]
    assert len(pages) == 3 and route.call_count == 3  # ordersCount 105 / pageSize 40


@respx.mock(assert_all_called=False)
async def test_wall_not_passed_fails_the_run_before_any_request():
    async def solver() -> str:
        raise BrowserError("no openmagic cookie")

    route = respx.get(url__startswith="https://zakupki360.ru/").mock(return_value=httpx.Response(200))
    async with httpx.AsyncClient() as client:
        with pytest.raises(TransportError, match="openmagic"):
            [p async for p in _src(client, solver=solver).iter_pages({})]
    assert route.call_count == 0


class _FakeContext:
    def __init__(self, jars):
        self.jars = list(jars)

    def set_default_timeout(self, ms):
        pass

    def set_default_navigation_timeout(self, ms):
        pass

    async def add_init_script(self, script):
        pass

    async def new_page(self):
        return _FakePage()

    async def cookies(self):
        return self.jars.pop(0) if len(self.jars) > 1 else self.jars[0]


class _FakePage:
    def __init__(self):
        self.visited = []

    async def route(self, pattern, handler):
        pass

    async def goto(self, url, **kw):
        self.visited.append(url)

    async def wait_for_timeout(self, ms):
        pass


class _FakeBrowser:
    def __init__(self, jars):
        self.context = _FakeContext(jars)

    async def new_context(self, **kw):
        return self.context


def _launcher(jars, closed):
    async def launch():
        async def close():
            closed.append(1)
        return _FakeBrowser(jars), close
    return launch


async def test_browser_solver_waits_for_the_cookie_and_closes_the_browser():
    closed = []
    jars = [[], [{"name": "other", "value": "x"}], [{"name": "openmagic", "value": "abc.DEF-123"}]]
    solver = BrowserCookieSolver(launcher=_launcher(jars, closed), poll_s=0.0)
    assert await solver() == "abc.DEF-123"
    assert closed == [1]


async def test_browser_solver_rejects_a_missing_or_unsafe_cookie():
    closed = []
    with pytest.raises(BrowserError, match="openmagic"):
        await BrowserCookieSolver(launcher=_launcher([[]], closed), cookie_wait_s=0.01, poll_s=0.0)()
    bad = [[{"name": "openmagic", "value": "a;b\r\nX: y"}]]
    with pytest.raises(BrowserError, match="openmagic"):
        await BrowserCookieSolver(launcher=_launcher(bad, closed), poll_s=0.0)()
    assert closed == [1, 1]


def test_descriptor():
    assert DESCRIPTOR.id == "zakupki360" and DESCRIPTOR.transport == "direct"
    assert DESCRIPTOR.allowlist == frozenset({"zakupki360.ru"})
    assert isinstance(DESCRIPTOR.factory(None, None), Zakupki360Source)
