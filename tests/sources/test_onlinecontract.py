"""onlinecontract (api.onlc.ru): public listing JSON, positions and the documents list from fixtures."""

import json
from datetime import UTC, datetime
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
        assert lot.kp_deadline is not None
        assert lot.procedure_type in ("D_KLP", "B_KL")
        assert lot.delivery_text is None or "недоступно" not in lot.delivery_text


def test_priced_lot_with_vat():
    lot = _lots()["592374"]
    assert lot.nmc == Decimal("1150000.06") and lot.nmc_with_vat is True and lot.currency == "RUB"
    assert lot.raw["nmc_without_vat"] == "942623"
    assert lot.customer_name == 'ООО "ТАИФ-СТ"'
    assert lot.kp_deadline == datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
    assert lot.evidence["kp_deadline"].quote == "Дата торгов: 2026-12-01T09:00:00+03:00"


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
    assert lot.kp_deadline == datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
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
    assert [p.next_cursor for p in pages] == [{"i": 1}, {"i": 0}]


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
