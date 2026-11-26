"""Фабрикант: action id discovery from the live page bundle, flight-stream parsing, ЕИС duplicates dropped."""

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import SourcePage
from mprobot.sources.base import ParseDriftError
from mprobot.sources.platforms.fabrikant import (
    CHUNK_BASE,
    DESCRIPTOR,
    DISCOVERY_URL,
    SEARCH_URL,
    ActionDiscoveryError,
    FabrikantSource,
    find_action_id,
    trade_list_chunks,
)

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "fabrikant"
ACTION = "60e903d6621aca0b4202bffe85734300640b1a76b3"
RSC = (FIX / "discovery.rsc.txt").read_text()


def _src(client=None, queries=("лицензии",)):
    return FabrikantSource(client, queries=queries, wait=wait_none())


def _lots():
    src = _src()
    out = {}
    for name in ("action-licenzii.txt", "action-po.txt"):
        for lot in src.parse(SourcePage(payload=(FIX / name).read_bytes(), page_number=1)):
            out[lot.external_id] = lot
    return out


def test_chunks_resolved_through_dollar_references():
    chunks = trade_list_chunks(RSC)
    assert len(chunks) == 10
    assert chunks[-1] == "static/chunks/0y2x19v4ptq6l.js"
    assert "static/chunks/16srx62m4qtqr.js" in chunks


def test_chunks_also_accept_literal_paths():
    page = '1a:I[5,["41","static/chunks/41-abc.js","/procedure/search/_next/static/chunks/x-1.js"],"TradeListMore"]\n'
    assert trade_list_chunks(page) == ["static/chunks/41-abc.js", "static/chunks/x-1.js"]


def test_no_module_row_raises_with_reason():
    with pytest.raises(ActionDiscoveryError, match="TradeListMore"):
        trade_list_chunks("0:{}\n")


def test_action_regex_on_real_chunk():
    assert find_action_id((FIX / "chunk-16srx62m4qtqr.js").read_text()) == ACTION
    assert find_action_id("var a=1;") is None


def test_only_lots_without_eis_number_ten_of_two_hundred():
    lots = _lots()
    assert len(lots) == 10
    for lot in lots.values():
        assert lot.raw["eis_number"] is None
        assert lot.platform == "fabrikant" and lot.title
        assert lot.nmc is not None and lot.currency == "RUB"
        assert lot.kp_deadline is None and lot.raw["date_unsealing"]  # bid opening is not a cutoff
        assert lot.published_at is not None
        assert lot.msp_only is False and lot.procedure_type
        assert lot.customer_inn is None and lot.items == () and lot.docs == ()


def test_commercial_lot_every_field():
    lot = _lots()["5598902-1"]
    assert lot.url == "https://fabrikant.ru/v2/trades/procedure/lot/view/Z_qf5yj_FpOnv_q1qQ3FeQ/AjLgNP8Zxir2Zso7mLWfnw"
    assert lot.title == ("Предоставление неисключительных прав (лицензий) на использование программного "
                         "обеспечения для системы Naumen Service Desk")
    assert lot.customer_name is None and lot.raw["organizer"] == 'ООО "НОВАПОРТ-ИТ"'  # empty customer list
    assert lot.nmc == Decimal("375000.00") and lot.nmc_with_vat is None
    assert lot.kp_deadline is None
    assert lot.raw["date_unsealing"] == "2026-12-11T13:00:00+03:00"
    assert lot.published_at == datetime(2026, 11, 19, 8, 20, 27, tzinfo=UTC)
    assert lot.procedure_type == "Тендер"
    assert lot.raw["section"] == "commercial" and lot.raw["status"] == 1
    assert "kp_deadline" not in lot.evidence


def test_rosatom_lot_with_customer_and_fraction_price():
    lot = _lots()["3517354-1"]
    assert lot.customer_name == 'Акционерное Общество "РУСБУРМАШ"'
    assert lot.raw["organizer"] == 'ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "АРМЗ СЕРВИС"'
    assert lot.nmc == Decimal("4499079.20")
    assert lot.procedure_type == "Запрос котировок"
    assert lot.url == "https://fabrikant.ru/trades/atom/PriceRequest/?action=view&id=60853"


def test_awaiting_start_status_kept():
    assert _lots()["5601614-1"].raw["status"] == 5


def test_stream_without_success_is_drift():
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b'0:{"a":"$@1"}\n1:{"error":"boom"}\n', page_number=1))


def _mock_discovery():
    respx.get(DISCOVERY_URL).mock(return_value=httpx.Response(200, text=RSC))
    respx.get(CHUNK_BASE + "static/chunks/16srx62m4qtqr.js").mock(
        return_value=httpx.Response(200, text=(FIX / "chunk-16srx62m4qtqr.js").read_text()))
    respx.get(url__regex=re.escape(CHUNK_BASE) + r".*").mock(return_value=httpx.Response(200, text="var x=1;"))


@respx.mock
async def test_iter_pages_discovers_action_then_posts():
    _mock_discovery()
    post = respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, content=(FIX / "action-licenzii.txt").read_bytes()))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензии", "1С", "Kaspersky")).iter_pages({})]
    assert len(pages) == 4  # count_all 112 -> two pages of 100 per word
    assert all(c.request.headers["Next-Action"] == ACTION for c in post.calls)
    body = json.loads(post.calls[0].request.content)
    assert body[0] == "purchases" and body[1]["query"] == "лицензии"
    assert body[1]["statuses"] == ["1", "5"] and body[1]["page_limit"] == "100"
    assert [p.next_cursor for p in pages] == [{"i": 0, "page": 2}, {"i": 1, "page": 1}, {"i": 1, "page": 2},
                                              {"i": 0, "page": 1}]
    assert [json.loads(c.request.content)[1]["page_number"] for c in post.calls] == ["1", "2", "1", "2"]


@respx.mock
async def test_stale_action_is_rediscovered_once():
    _mock_discovery()
    post = respx.post(SEARCH_URL).mock(side_effect=[
        httpx.Response(404, text="Server action not found."),
        httpx.Response(200, content=(FIX / "action-licenzii.txt").read_bytes()),
        httpx.Response(200, content=(FIX / "action-licenzii.txt").read_bytes()),
    ])
    async with httpx.AsyncClient() as client:
        src = _src(client)
        src.action_id = "deadbeef" * 5
        pages = [p async for p in src.iter_pages({})]
    assert len(pages) == 2 and post.calls[-1].request.headers["Next-Action"] == ACTION


@respx.mock
async def test_probe_reports_discovery_failure_reason():
    respx.get(DISCOVERY_URL).mock(return_value=httpx.Response(200, text="0:{}\n"))
    async with httpx.AsyncClient() as client:
        result = await _src(client).probe()
    assert result.ok is False and "TradeListMore" in result.detail


def test_descriptor():
    assert DESCRIPTOR.id == "fabrikant" and DESCRIPTOR.transport == "direct"
    assert DESCRIPTOR.allowlist == {"www.fabrikant.ru"}
    assert isinstance(DESCRIPTOR.factory(None, None), FabrikantSource)


def test_empty_customer_list_gives_no_customer_but_keeps_organizer():
    lots = _lots()
    blank = [lot for lot in lots.values() if not lot.raw["listing"]["fields"].get("customers")]
    assert blank, "fixture has lots without customers"
    for lot in blank:
        assert lot.customer_name is None and lot.raw["organizer"]


@respx.mock
async def test_pages_bounded_per_word_and_resume_from_cursor():
    _mock_discovery()
    payload = (FIX / "action-licenzii.txt").read_text().replace('"count_all":112', '"count_all":5000')
    payload = payload.replace('"pages":2', '"pages":50')
    post = respx.post(SEARCH_URL).mock(return_value=httpx.Response(200, text=payload))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензии", "Kaspersky")).iter_pages({"i": 0, "page": 3})]
    numbers = [(json.loads(c.request.content)[1]["query"], json.loads(c.request.content)[1]["page_number"])
               for c in post.calls]
    # cap hit mid-keyword: the run ends and the cursor keeps the keyword at its next page
    assert numbers == [("лицензии", str(n)) for n in range(3, 8)]
    assert pages[3].next_cursor == {"i": 0, "page": 7} and pages[-1].next_cursor == {"i": 0, "page": 8}
    async with httpx.AsyncClient() as client:
        resumed = [p async for p in _src(client, queries=("лицензии", "Kaspersky")).iter_pages(pages[-1].next_cursor)]
    again = [(json.loads(c.request.content)[1]["query"], json.loads(c.request.content)[1]["page_number"])
             for c in post.calls[5:]]
    assert again == [("лицензии", str(n)) for n in range(8, 13)]
    assert resumed[-1].next_cursor == {"i": 0, "page": 13}
