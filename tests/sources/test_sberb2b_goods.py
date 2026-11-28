"""СберB2B goods API pagination: every row of a long need is read, an incomplete list is marked, 429 propagates."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx
from test_sberb2b_card import FIX, NC_43, NEED_43, _goods_url, _listing, _src

from mprobot.core.margin import Offer
from mprobot.core.rule_config import RuleConfig
from mprobot.core.score import PASS, UNKNOWN, ItemMatch, LotView, evaluate
from mprobot.sources.base import RateLimitError


def _good(i: int) -> dict:
    return {"c_id": f"g{i}", "c_description": f"Лицензия ПО позиция {i}", "c_priceWithTax": 100.0, "c_count": 1.0,
            "c_tax": 0.0, "c_unitName": "шт"}


def _pages(n_rows: int, *, total: bool = True, limit: int = 20):
    rows = [_good(i) for i in range(n_rows)]

    def answer(request):
        page = int(request.url.params["page"])
        chunk = rows[(page - 1) * limit: page * limit]
        data = {"page": page, "limit": limit, "goods": chunk}
        if total:
            data["total"] = n_rows
        return httpx.Response(200, json={"success": True, "data": data})
    return answer


async def _card(answer) -> tuple:
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        router.get(f"https://sberb2b.ru/needs/{NEED_43}").mock(
            return_value=httpx.Response(200, content=(FIX / "need-43005583.html").read_bytes()))
        route = router.get(_goods_url(NC_43)).mock(side_effect=answer)
        lot = await _src(client).fetch_card(_listing(NEED_43))
    return lot, route


@pytest.mark.asyncio
async def test_101_goods_are_all_read():
    lot, route = await _card(_pages(101))
    assert len(lot.items) == 101 and route.call_count == 6
    assert "goods_incomplete" not in lot.raw


@pytest.mark.asyncio
async def test_a_full_page_without_total_reads_the_next_page():
    lot, route = await _card(_pages(25, total=False))
    assert len(lot.items) == 25 and route.call_count == 2
    assert "goods_incomplete" not in lot.raw


@pytest.mark.asyncio
async def test_goods_beyond_the_page_cap_mark_the_lot_incomplete():
    lot, route = await _card(_pages(450))
    assert route.call_count == 20 and len(lot.items) == 400
    assert lot.raw["goods_incomplete"] is True
    assert "400" in lot.evidence["goods_incomplete"].quote and "450" in lot.evidence["goods_incomplete"].quote


@pytest.mark.asyncio
async def test_429_from_the_goods_api_reaches_the_collector():
    with pytest.raises(RateLimitError):
        await _card(lambda request: httpx.Response(429))


def test_incomplete_goods_send_the_deal_to_manager_review():
    now = datetime(2026, 11, 28, tzinfo=UTC)
    base = dict(title="Лицензии", nmc=Decimal("1000"), nmc_with_vat=True, currency="RUB",
                kp_deadline=now + timedelta(days=5), msp_only=False, items=(("Лицензия", Decimal("1"), None),))
    offer = Offer(offer_id="OF-1", vendor="V", price=Decimal("100"), vat=Decimal("0.22"), price_includes_vat=True)
    matches = [ItemMatch(name="Лицензия", qty=Decimal("1"), matched=True, offer=offer, confidence=Decimal("0.95"),
                         needs_check=False)]
    full = evaluate(LotView.build(**base), None, matches, now, RuleConfig())
    partial = evaluate(LotView.build(**base, items_incomplete=True), None, matches, now, RuleConfig())
    assert full.criteria["C5"].state == PASS
    assert partial.review_required
    assert partial.criteria["C5"].state == UNKNOWN and "не полностью" in partial.criteria["C5"].why


def test_lot_view_reads_the_incomplete_mark_from_the_row():
    class Row:
        title, nmc, nmc_with_vat, currency = "t", None, None, None
        kp_deadline = procedure_type = msp_only = None
        evidence = {}
        raw = {"goods_incomplete": True}

    assert LotView.from_row(Row(), []).items_incomplete is True
    Row.raw = None
    assert LotView.from_row(Row(), []).items_incomplete is False


def test_card_fixture_still_complete():
    data = json.loads((FIX / "goods-a47d53e2.json").read_bytes())
    assert data["data"]["total"] == 1


def _c5_from_card(lot) -> str:
    """C5 of the card lot with every item fully matched and priced well inside the НМЦ."""
    offer = Offer(offer_id="OF-1", vendor="V", price=Decimal("1"), vat=Decimal("0.22"), price_includes_vat=True)
    matches = [ItemMatch(name=i.name, qty=i.qty or Decimal("1"), matched=True, offer=offer,
                         confidence=Decimal("0.95"), needs_check=False) for i in lot.items]
    now = datetime(2026, 10, 12, 9, tzinfo=UTC)
    return evaluate(LotView.from_candidate(lot), None, matches, now, RuleConfig()).criteria["C5"].state


@pytest.mark.asyncio
async def test_an_empty_page_short_of_the_advertised_total_marks_the_lot_incomplete():
    rows = [_good(i) for i in range(20)]

    def answer(request):
        page = int(request.url.params["page"])
        chunk = rows if page == 1 else []  # the API stops answering rows before `total`
        return httpx.Response(200, json={"success": True, "data": {"page": page, "limit": 20, "goods": chunk,
                                                                   "total": 35}})
    lot, route = await _card(answer)
    assert route.call_count == 2 and len(lot.items) == 20
    assert lot.raw["goods_incomplete"] is True
    assert "35" in lot.evidence["goods_incomplete"].quote
    assert _c5_from_card(lot) != PASS


@pytest.mark.asyncio
async def test_a_goods_fetch_error_marks_the_summary_line_incomplete():
    lot, _ = await _card(lambda request: httpx.Response(404))
    assert len(lot.items) == 1  # the need's own summary line stands in for the goods
    assert lot.raw["goods_error"] and lot.raw["goods_incomplete"] is True
    assert _c5_from_card(lot) != PASS


@pytest.mark.asyncio
async def test_a_null_entry_on_a_full_page_is_not_taken_for_the_short_final_page():
    rows = [_good(i) for i in range(30)]

    def answer(request):
        page = int(request.url.params["page"])
        chunk = [*rows[:19], None] if page == 1 else rows[20:30]  # no total: page 1 is full (20 entries)
        return httpx.Response(200, json={"success": True, "data": {"page": page, "limit": 20, "goods": chunk}})
    lot, route = await _card(answer)
    assert route.call_count == 2 and len(lot.items) == 29  # page 2 was read
    assert lot.raw["goods_incomplete"] is True  # the null entry is a line never read
    assert _c5_from_card(lot) != PASS
