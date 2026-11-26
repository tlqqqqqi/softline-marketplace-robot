"""onlinecontract (api.onlc.ru): public listing JSON, positions and the documents list from fixtures."""

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import DocRef, LotItem, SourcePage
from mprobot.sources.base import ParseDriftError
from mprobot.sources.platforms.onlinecontract import API, DESCRIPTOR, LISTING_URL, OnlinecontractSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "onlinecontract"


def _src(client=None, queries=("лицензия",)):
    return OnlinecontractSource(client, queries=queries, wait=wait_none())


def _lots(name="listing-active.json"):
    return {lot.external_id: lot for lot in _src().parse(SourcePage(payload=(FIX / name).read_bytes(), page_number=1))}


def test_twelve_active_lots_every_common_field():
    lots = _lots()
    assert len(lots) == 12
    for lot in lots.values():
        assert lot.platform == "onlinecontract"
        assert lot.url == f"https://onlinecontract.ru/tenders/{lot.external_id}"
        assert lot.title and lot.customer_name
        assert lot.customer_inn is None and lot.msp_only is None and lot.published_at is None
        assert lot.kp_deadline is None and lot.raw["session_at"]  # session start is not a cutoff
        assert lot.procedure_type in ("D_KLP", "B_KL")
        assert lot.delivery_text is None or "недоступно" not in lot.delivery_text


def test_priced_lot_with_vat():
    lot = _lots()["592374"]
    assert lot.nmc == Decimal("1150000.06") and lot.nmc_with_vat is True and lot.currency == "RUB"
    assert lot.raw["nmc_without_vat"] == "942623"
    assert lot.customer_name == 'ООО "ТАИФ-СТ"'
    assert lot.kp_deadline is None and "kp_deadline" not in lot.evidence
    assert lot.raw["session_at"] == "2026-12-01T09:00:00+03:00"
    assert lot.evidence["session_at"].quote == "Дата торгов: 2026-12-01T09:00:00+03:00"
    assert lot.evidence["nmc_with_vat"].quote == "useNDS=1, nds=20, startPrice=1150000.06, clearStartPrice=942623"


def test_hidden_price_and_payment_terms():
    lot = _lots()["592375"]
    assert lot.nmc is None and lot.nmc_with_vat is None and lot.currency == "RUB"
    assert lot.payment_text == "Согласно договору"
    assert lot.procedure_type == "B_KL"
    assert lot.customer_name == 'АКЦИОНЕРНОЕ ОБЩЕСТВО "АММОНИЙ"'


def test_software_lot_from_keyword_listing():
    lot = _lots("listing-licenzia.json")["591550"]
    assert lot.title == "Лицензия Kaspersky MLAD"
    assert lot.customer_name == 'Акционерное общество "ТАИФ-НК"'
    assert lot.nmc == Decimal("21437840.00") and lot.nmc_with_vat is True
    assert lot.raw["session_at"] == "2026-11-30T12:00:00+03:00"
    assert lot.payment_text is None


def test_223_fz_lot_skipped():
    data = json.loads((FIX / "listing-active.json").read_bytes())
    data["data"][0]["fz223"] = 1
    lots = _src().parse(SourcePage(payload=json.dumps(data).encode(), page_number=1))
    assert "592379" not in {lot.external_id for lot in lots} and len(lots) == 11


def test_not_json_is_drift():
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b"<html>", page_number=1))


@respx.mock
async def test_iter_pages_query_params_and_cursor():
    route = respx.get(LISTING_URL).mock(
        return_value=httpx.Response(200, content=(FIX / "listing-licenzia.json").read_bytes()))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензия", "Kaspersky")).iter_pages({})]
    params = route.calls[0].request.url.params
    assert params["filters[search]"] == "лицензия" and params["filters[status]"] == "1"
    assert params["include"] == "owner" and params["limit"] == "100"
    assert params["offset"] == "0"
    assert [p.next_cursor for p in pages] == [{"i": 1, "page": 1}, {"i": 0, "page": 1}]  # total 3 -> one page


@respx.mock
async def test_fetch_card_positions_and_documents_list():
    respx.get(f"{API}/592323/positions").mock(
        return_value=httpx.Response(200, content=(FIX / "card-592323-positions.json").read_bytes()))
    respx.get(f"{API}/592323/documents").mock(
        return_value=httpx.Response(200, content=(FIX / "card-592323-documents.json").read_bytes()))
    lot = _lots("listing-licenzia.json")["592323"]
    assert lot.payment_text == "Согласно договору"
    async with httpx.AsyncClient() as client:
        card = await _src(client).fetch_card(lot)
    assert len(card.items) == 2
    assert card.items[0] == LotItem(
        name='Комплекс безопасности "Континент" Версия 4. Узел безопасности. Аппаратная платформа IPC-R300',
        qty=Decimal("1"), unit="шт.", unit_price=None)
    assert card.items[1].name.startswith('Право на использование ПО "Комплекс безопасности')
    assert card.payment_text == "Оплата в течение 30 календарных  дней после поставки продукции"
    assert card.delivery_text == "Срок поставки: 15-20 календарных  дней"
    assert card.docs == (
        DocRef(name="референс-лист на материалы.doc", url=f"{API}/592323/documents/7229181", size_hint=35328),
        DocRef(name="Реквизиты АО КМПО.doc", url=f"{API}/592323/documents/7229182", size_hint=32256),
    )
    assert card.raw["docs_need_recaptcha"] is True
    assert card.evidence["payment_text"].source == "card"


@respx.mock
async def test_fetch_card_positions_500_keeps_lot():
    respx.get(f"{API}/592323/positions").mock(return_value=httpx.Response(500))
    respx.get(f"{API}/592323/documents").mock(
        return_value=httpx.Response(200, content=(FIX / "card-592323-documents.json").read_bytes()))
    lot = _lots("listing-licenzia.json")["592323"]
    async with httpx.AsyncClient() as client:
        card = await _src(client).fetch_card(lot)
    assert card.items == () and len(card.docs) == 2


def test_descriptor():
    assert DESCRIPTOR.id == "onlinecontract" and DESCRIPTOR.transport == "direct"
    assert DESCRIPTOR.allowlist == {"api.onlc.ru"}
    assert isinstance(DESCRIPTOR.factory(None, None), OnlinecontractSource)


def _row_lot(**changes):
    data = json.loads((FIX / "listing-active.json").read_bytes())
    row = next(r for r in data["data"] if r["id"] == 592374)
    row.update(changes)
    data["data"] = [row]
    return list(_src().parse(SourcePage(payload=json.dumps(data).encode(), page_number=1)))[0]


def test_vat_flag_only_from_explicit_evidence():
    assert _row_lot().nmc_with_vat is True
    assert _row_lot(useNDS=None).nmc_with_vat is None  # missing flag
    assert _row_lot(clearStartPrice=0).nmc_with_vat is None  # hidden net price
    assert _row_lot(useNDS=0, clearStartPrice=1150000.06).nmc_with_vat is False  # no VAT, net == gross
    assert _row_lot(useNDS=0).nmc_with_vat is None  # conflicting: no VAT but net < gross
    assert _row_lot(useNDS=1, clearStartPrice=1150000.06).nmc_with_vat is None  # conflicting


def test_listing_delivery_terms_have_evidence():
    lot = _row_lot(deliveryPlace="г. Казань", deliveryTime="30 дней")
    assert lot.delivery_text == "г. Казань; 30 дней"
    assert lot.evidence["delivery_text"].quote == "г. Казань; 30 дней"


@respx.mock
async def test_offset_pages_bounded_per_word_and_resume():
    body = json.loads((FIX / "listing-licenzia.json").read_bytes())
    body["meta"]["total"] = 5000
    route = respx.get(LISTING_URL).mock(return_value=httpx.Response(200, json=body))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензия", "Kaspersky")).iter_pages({"i": 0, "page": 2})]
    got = [(c.request.url.params["filters[search]"], c.request.url.params["offset"]) for c in route.calls]
    # cap hit mid-keyword: the run ends and the cursor keeps the keyword at its next page
    assert got == [("лицензия", str(100 * n)) for n in range(1, 6)]
    assert pages[0].next_cursor == {"i": 0, "page": 3} and pages[-1].next_cursor == {"i": 0, "page": 7}
    async with httpx.AsyncClient() as client:
        resumed = [p async for p in _src(client, queries=("лицензия", "Kaspersky")).iter_pages(pages[-1].next_cursor)]
    again = [(c.request.url.params["filters[search]"], c.request.url.params["offset"]) for c in route.calls[5:]]
    assert again == [("лицензия", str(100 * n)) for n in range(6, 11)]
    assert resumed[-1].next_cursor == {"i": 0, "page": 12}


@respx.mock
async def test_exhausted_word_advances_to_next_keyword():
    body = json.loads((FIX / "listing-licenzia.json").read_bytes())
    body["meta"]["total"] = 250  # three pages
    route = respx.get(LISTING_URL).mock(return_value=httpx.Response(200, json=body))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензия", "Kaspersky")).iter_pages({})]
    got = [(c.request.url.params["filters[search]"], c.request.url.params["offset"]) for c in route.calls]
    assert got == [("лицензия", "0"), ("лицензия", "100"), ("лицензия", "200"),
                   ("Kaspersky", "0"), ("Kaspersky", "100"), ("Kaspersky", "200")]
    assert pages[2].next_cursor == {"i": 1, "page": 1} and pages[-1].next_cursor == {"i": 0, "page": 1}
