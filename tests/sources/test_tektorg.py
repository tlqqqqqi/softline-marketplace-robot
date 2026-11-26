"""ТЭК-Торг: listing JSON (market + zakupki sections) and the market card SSR, from captured fixtures."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import DocRef, LotCandidate, SourcePage
from mprobot.sources.base import ParseDriftError
from mprobot.sources.platforms.tektorg import CARD_URL, DESCRIPTOR, LISTING_URL, SECTIONS, TektorgSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "tektorg"


def _page(name: str) -> SourcePage:
    return SourcePage(payload=(FIX / name).read_bytes(), page_number=1)


def _src(client=None, queries=("лицензии",)) -> TektorgSource:
    return TektorgSource(client, queries=queries, wait=wait_none())


def _all_lots() -> dict[str, LotCandidate]:
    src = _src()
    lots = list(src.parse(_page("listing-market.json"))) + list(src.parse(_page("listing-zakupki.json")))
    return {lot.external_id: lot for lot in lots}


def test_only_accepting_lots_from_both_sections_at_least_ten():
    lots = _all_lots()
    assert len(lots) >= 10
    assert set(lots) == {
        "20382819", "20363997", "20398921", "20398799", "20384890", "20399831", "20372970", "20399979",
        "20379306", "20385833", "20373121", "20389268", "20391882", "20375136", "20388138",
    }
    for lot in lots.values():
        assert lot.platform == "tektorg"
        assert lot.title and lot.customer_name
        assert lot.customer_inn and lot.customer_inn.isdigit() and len(lot.customer_inn) in (10, 12)
        assert lot.kp_deadline is not None and lot.published_at is not None
        assert lot.msp_only in (True, False)
        assert lot.procedure_type
        assert lot.items == ()  # ОКПД2 is classification, not positions
        assert lot.raw["okpd2"] and all(isinstance(code, str) for code in lot.raw["okpd2"])


def test_market_lot_every_field():
    lot = _all_lots()["20382819"]
    assert lot.url == "https://www.tektorg.ru/market/procedures/20382819"
    assert lot.title == "Закупка лицензий на ПО Касперского для АО «Самаранефтепродукт»"
    assert lot.customer_name == 'Акционерное общество "Самаранефтепродукт"'
    assert lot.customer_inn == "6317019121"
    assert lot.region is None
    assert lot.nmc is None and lot.currency is None and lot.nmc_with_vat is None  # «НМЦ не установлена»
    assert lot.published_at == datetime(2026, 11, 20, 12, 7, 25, tzinfo=UTC)
    assert lot.kp_deadline == datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
    assert lot.procedure_type == "Ценовой запрос (с закрытыми ценами)"
    assert lot.msp_only is False
    assert lot.items == () and lot.raw["okpd2"] == ["62.01.29.190"]
    assert lot.payment_text is None and lot.docs == ()
    assert lot.raw["section"] == "market" and lot.raw["kpp"] == "631050001"
    assert lot.evidence["nmc"].quote == "НМЦ не установлена"
    assert lot.evidence["kp_deadline"].quote == "2026-11-27T13:00:00+03:00"


def test_zakupki_lot_every_field():
    lot = _all_lots()["20379306"]
    assert lot.url == "https://zakupki.tektorg.ru/#com/procedure/view/procedure/239987"
    assert lot.title.startswith("Предоставление (передача) на условиях простой") and not lot.title.endswith("\n")
    assert lot.customer_inn == "7830001927"
    assert lot.nmc == Decimal("10552150.00") and lot.currency == "RUB"
    assert lot.nmc_with_vat is None
    assert lot.kp_deadline == datetime(2026, 11, 27, 5, 0, tzinfo=UTC)
    assert lot.published_at == datetime(2026, 11, 19, 13, 44, 2, tzinfo=UTC)
    assert lot.procedure_type == "Аукцион"
    assert lot.msp_only is True
    assert lot.items == () and lot.raw["okpd2"][0] == "62.01.11.000"
    assert lot.raw["registry_number"] == "ЗП26111976"
    assert lot.evidence["nmc"].quote == "10552150 ₽"


def test_not_an_envelope_is_drift():
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b"<html>challenge</html>", page_number=1))
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b'{"total": 5, "currentPage": 1, "limitPage": 50, "data": []}',
                                page_number=1))


def test_honest_empty_envelope_is_zero_lots():
    page = SourcePage(payload=b'{"totalPages":0,"currentPage":1,"limitPage":50,"hash":"x"}', page_number=1)
    assert list(_src().parse(page)) == []


def test_unknown_status_is_row_error():
    data = json.loads((FIX / "listing-market.json").read_bytes())
    data["data"][0]["statusName"] = "Новый статус"
    result = _src().parse(SourcePage(payload=json.dumps(data).encode(), page_number=1))
    assert result.errors == 1


@respx.mock
async def test_iter_pages_posts_limit_50_per_section_and_cursor_advances():
    route = respx.post(LISTING_URL).mock(
        return_value=httpx.Response(200, content=(FIX / "listing-market.json").read_bytes()))
    async with httpx.AsyncClient() as client:
        src = _src(client, queries=("лицензии", "ПО", "Kaspersky"))
        pages = [p async for p in src.iter_pages({"i": 0})]
    bodies = [json.loads(call.request.content) for call in route.calls]
    assert [b["params"]["name"] for b in bodies] == ["лицензии", "лицензии", "Kaspersky", "Kaspersky"]  # 2-char skipped
    assert all(b["params"]["limit"] == 50 for b in bodies)
    assert [b["params"]["sectionsCodes"] for b in bodies[:2]] == [[s] for s in SECTIONS]
    assert [p.next_cursor for p in pages] == [None, {"i": 1}, None, {"i": 0}]


@respx.mock
async def test_iter_pages_resumes_from_cursor():
    route = respx.post(LISTING_URL).mock(
        return_value=httpx.Response(200, content=(FIX / "listing-market.json").read_bytes()))
    async with httpx.AsyncClient() as client:
        src = _src(client, queries=("лицензии", "Kaspersky"))
        [p async for p in src.iter_pages({"i": 1})]
    assert {json.loads(c.request.content)["params"]["name"] for c in route.calls} == {"Kaspersky"}


@respx.mock
async def test_fetch_card_adds_payment_region_delivery_docs():
    respx.get(CARD_URL.format(id=20384890)).mock(
        return_value=httpx.Response(200, content=(FIX / "card-20384890.html").read_bytes()))
    lot = _all_lots()["20384890"]
    async with httpx.AsyncClient() as client:
        card = await _src(client).fetch_card(lot)
    assert card.payment_text.startswith("Сублицензиат выплачивает Лицензиату вознаграждение")
    assert "в течение 70 дней" in card.payment_text
    assert card.region == "Краснодарский край"
    assert card.delivery_text == (
        "Краснодарский край, г Туапсе, ул Сочинская, д 1; срок: 10 дн. с момента заключения договора")
    assert len(card.docs) == 8
    assert card.docs[1] == DocRef(
        name="Приложение__1_Форма_КП__ТКП_.xlsx",
        url="https://api.tektorg.ru/open-api/documents/procedure/20932368",
        size_hint=14843,
    )
    assert card.raw["contact"] == {"person": "Чернухин Данил Олегович", "email": "DO_Chernukhin@rn-tnpz.ru",
                                   "phone": "8 861 67 74103"}
    assert card.evidence["payment_text"].source == "card"
    assert card.evidence["payment_text"].url == CARD_URL.format(id=20384890)
    assert card.customer_inn == "2365004375" and card.title == lot.title


async def test_fetch_card_skips_zakupki_section():
    lot = _all_lots()["20379306"]
    assert await _src(None).fetch_card(lot) is lot


@respx.mock
async def test_probe_reports_ok_and_failure():
    respx.post(LISTING_URL).mock(side_effect=[
        httpx.Response(200, content=(FIX / "listing-market.json").read_bytes()),
        httpx.Response(422, json={"message": "Request failed with status code 422"}),
    ])
    async with httpx.AsyncClient() as client:
        src = _src(client)
        assert (await src.probe()).ok is True
        bad = await src.probe()
    assert bad.ok is False and "422" in bad.detail


def test_descriptor():
    assert DESCRIPTOR.id == "tektorg" and DESCRIPTOR.transport == "direct"
    assert DESCRIPTOR.allowlist == {"www.tektorg.ru", "api.tektorg.ru"}
    assert DESCRIPTOR.enabled_by_default is True
    assert isinstance(DESCRIPTOR.factory(None, None), TektorgSource)


@respx.mock
async def test_fetch_card_keeps_only_https_docs_on_allowlisted_hosts():
    html = (FIX / "card-20384890.html").read_text()
    good = "https://api.tektorg.ru/open-api/documents/procedure/20932367"
    html = html.replace(good, "http://api.tektorg.ru/open-api/documents/procedure/20932367", 1)
    html = html.replace("https://api.tektorg.ru/open-api/documents/procedure/20932368",
                        "https://evil.example/x", 1)
    html = html.replace("https://api.tektorg.ru/open-api/documents/procedure/20932370",
                        "/open-api/documents/procedure/20932370", 1)
    respx.get(CARD_URL.format(id=20384890)).mock(return_value=httpx.Response(200, text=html))
    lot = _all_lots()["20384890"]
    async with httpx.AsyncClient() as client:
        card = await _src(client).fetch_card(lot)
    urls = [d.url for d in card.docs]
    assert len(urls) == 6
    assert "https://www.tektorg.ru/open-api/documents/procedure/20932370" in urls  # relative resolved
    assert all(u.startswith("https://") and "evil" not in u for u in urls)
