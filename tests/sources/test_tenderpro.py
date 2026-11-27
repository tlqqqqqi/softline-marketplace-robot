# ruff: noqa: E501  (expected values copied verbatim from the captures)
"""Tender.Pro: title search listing + public card behind the "Testing..." shield, on captured pages.

Live 2026-11-27: listing_title_licenzii.html (tender_name=лицензии), listing_title_po.html
(tender_name=программного обеспечения), listing_title_no_data.html (a word with no hits),
card_1272039.html, card_1273071.html, shield_challenge_2026-11-27.html. Earlier captures:
listing_open_purchases_p0.html (paginated firehose), listing_sales_only_p0.html (sales section),
card_1224918.html (transparent purchase without «Прием заявок до»), shield_challenge.html.
"""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import LotItem, SourcePage
from mprobot.sources.base import ParseDriftError, TransportError
from mprobot.sources.platforms.tenderpro import CARD_URL, DESCRIPTOR, LISTING_URL, TenderproSource, has_more
from mprobot.sources.registry import load_descriptors
from mprobot.sources.shields.tenderpro import TenderproShieldError

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "tenderpro"
CHALLENGE = (FIX / "shield_challenge_2026-11-27.html").read_bytes()
COOKIE = "res=B159D0C4433CC7BFC4978B4F598AFC20752E1C7C381042"  # accepted live 2026-11-27
LICENZII = (FIX / "listing_title_licenzii.html").read_bytes()
PO = (FIX / "listing_title_po.html").read_bytes()


def _page(name: str) -> SourcePage:
    return SourcePage(payload=(FIX / name).read_bytes(), page_number=1)


def _src(client=None, queries=("лицензии",)) -> TenderproSource:
    return TenderproSource(client, queries=queries, wait=wait_none())


def _lots(name: str) -> dict:
    return {lot.external_id: lot for lot in _src().parse(_page(name))}


def test_title_search_rows_every_field():
    lots = _lots("listing_title_licenzii.html")
    assert list(lots) == ["1274107", "1273071", "1272039", "1269816"]
    lot = lots["1272039"]
    assert lot.platform == "tenderpro"
    assert lot.url == "https://www.tender.pro/api/tender/1272039/view_public"
    assert lot.title == "Выбор поставщика на поставку лицензий Kaspersky сроком 3 года"
    assert lot.customer_name == "Корсис"
    assert lot.customer_inn is None and lot.region is None
    assert lot.nmc is None and lot.nmc_with_vat is None and lot.currency is None  # the platform shows no prices
    assert lot.published_at == datetime(2026, 11, 22, 21, 0, tzinfo=UTC)  # «Создан» 23.11.2026, 00:00 MSK
    assert lot.kp_deadline == datetime(2026, 11, 30, 14, 0, tzinfo=UTC)  # 30.11.2026 17:00 MSK
    assert lot.procedure_type == "Открытый тендер на закупку"
    assert lot.items == () and lot.docs == ()
    assert lot.evidence["kp_deadline"].quote == "Прием до: 30.11.2026 17:00 (MSK)"
    assert lot.raw["customer_id"] == "346255"


def test_stage_title_keeps_the_root_reference_and_drops_its_own_id():
    lot = _lots("listing_title_licenzii.html")["1273071"]
    assert lot.title == 'Закупка для АО "СибВАМИ": лицензии на право использования nanoCAD на 1 год для АО «СибВАМИ» (id1268356) (2-й этап торгов)'


def test_no_data_page_is_an_honest_zero():
    assert list(_src().parse(_page("listing_title_no_data.html"))) == []


def test_firehose_page_parses_and_reports_more_pages():
    parsed = _src().parse(_page("listing_open_purchases_p0.html"))
    assert len(parsed) == 24 and parsed.errors == 0  # 25 rows, 1227874 is invitation-only (view_closed)
    assert "1227874" not in {lot.external_id for lot in parsed}
    from selectolax.lexbor import LexborHTMLParser
    assert has_more(LexborHTMLParser(_page("listing_open_purchases_p0.html").payload)) is True
    assert has_more(LexborHTMLParser(LICENZII)) is False


def test_sales_section_page_is_drift_not_an_empty_success():
    with pytest.raises(ParseDriftError, match="sales"):
        _src().parse(_page("listing_sales_only_p0.html"))


def test_page_without_rows_and_without_marker_is_drift():
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b"<html><body>maintenance</body></html>", page_number=1))


def test_card_adds_organizer_items_currency_delivery():
    lot = _lots("listing_title_licenzii.html")["1272039"]
    src = _src()
    card = src.parse_card(lot, (FIX / "card_1272039.html").read_bytes())
    assert card.customer_name == "ООО Корсис"
    assert card.currency == "RUB"
    assert card.kp_deadline == datetime(2026, 11, 30, 14, 0, tzinfo=UTC)
    assert card.delivery_text == "Поставка до: 25 декабря 2026 г."
    assert len(card.items) == 4
    assert card.items[0].name.startswith("Kaspersky Symphony EDR Russian Edition. 5000+ Node 3 year Renewal")
    assert (card.items[0].qty, card.items[0].unit) == (Decimal("29000"), "шт")
    assert card.items[3] == LotItem(name=card.items[3].name, qty=Decimal("1"), unit="шт")
    assert card.items[3].name.startswith("Техническая поддержка на 36 месяцев к ПО KL4250RASTR")
    assert "Кол-во" not in card.items[3].name
    assert card.requirements_text.startswith("Заявки принимаются строго через ЭТП Tender.pro")
    assert card.docs == ()  # file links lead to a robots-disallowed page: names only
    assert card.raw["doc_names"] == ["Шаблон_КП_Лицензии_Kaspersky.xlsx"]
    assert card.evidence["items"].source == "card"


def test_card_with_ten_positions_and_licence_unit():
    lot = _lots("listing_title_licenzii.html")["1273071"]
    card = _src().parse_card(lot, (FIX / "card_1273071.html").read_bytes())
    assert card.customer_name == "АО Сибирский научно-исследовательский конструкторский и проектный институт алюминиевой и электродной промышленности."
    assert len(card.items) == 10 and {i.unit for i in card.items} == {"лицензия"}
    assert card.items[3].qty == Decimal("93")
    assert len(card.raw["doc_names"]) == 4


def test_card_without_deadline_tag_keeps_the_listing_deadline():
    lot = _lots("listing_title_licenzii.html")["1272039"]
    card = _src().parse_card(lot, (FIX / "card_1224918.html").read_bytes())
    assert card.kp_deadline == lot.kp_deadline


def _shielded(request: httpx.Request) -> httpx.Response:
    if request.headers.get("cookie") != COOKIE:
        return httpx.Response(503, content=CHALLENGE)
    return httpx.Response(200, content=LICENZII if request.url.params["tender_name"] == "лицензии" else PO)


@respx.mock
async def test_shield_solved_once_then_every_request_carries_the_cookie():
    route = respx.get(LISTING_URL).mock(side_effect=_shielded)
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензии", "программного обеспечения")).iter_pages({})]
    assert [p.payload for p in pages] == [LICENZII, PO]
    assert [p.next_cursor for p in pages] == [{"i": 1, "page": 1}, {"i": 0, "page": 1}]
    assert route.call_count == 3  # challenge, then two words with the cookie
    params = route.calls[-1].request.url.params
    assert params["tender_name"] == "программного обеспечения" and params["filtered"] == "1"
    assert params["tender_type"] == "90" and params["tender_state"] == "1" and params["page"] == "0"
    assert "Mozilla/5.0" in route.calls[-1].request.headers["user-agent"]


@respx.mock
async def test_shield_that_keeps_challenging_fails_after_one_solve_and_one_retry():
    route = respx.get(LISTING_URL).mock(return_value=httpx.Response(503, content=CHALLENGE))
    async with httpx.AsyncClient() as client:
        src = _src(client)
        with pytest.raises(TenderproShieldError, match="one solve"):
            [p async for p in src.iter_pages({})]
    assert route.call_count == 3  # the challenge, the solved request and its one retry


@respx.mock
async def test_a_plain_503_is_not_mistaken_for_the_shield():
    respx.get(LISTING_URL).mock(return_value=httpx.Response(503, content=b"down"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(TransportError) as info:
            [p async for p in _src(client).iter_pages({})]
    assert not isinstance(info.value, TenderproShieldError)


@respx.mock
async def test_answer_for_another_word_is_drift():
    respx.get(LISTING_URL).mock(return_value=httpx.Response(200, content=PO))
    async with httpx.AsyncClient() as client:
        with pytest.raises(ParseDriftError, match="tender_name"):
            [p async for p in _src(client, queries=("лицензии",)).iter_pages({})]


@respx.mock
async def test_fetch_card_goes_through_the_same_shield():
    respx.get(CARD_URL.format(id="1272039")).mock(
        side_effect=lambda r: httpx.Response(200, content=(FIX / "card_1272039.html").read_bytes())
        if r.headers.get("cookie") == COOKIE else httpx.Response(503, content=CHALLENGE))
    lot = _lots("listing_title_licenzii.html")["1272039"]
    async with httpx.AsyncClient() as client:
        card = await _src(client).fetch_card(lot)
    assert len(card.items) == 4 and card.customer_name == "ООО Корсис"


def test_descriptor_and_registry():
    assert DESCRIPTOR.id == "tenderpro" and DESCRIPTOR.transport == "ru"
    assert DESCRIPTOR.allowlist == frozenset({"www.tender.pro"})
    assert load_descriptors()["tenderpro"] is DESCRIPTOR
    src = DESCRIPTOR.factory(None, None)
    assert isinstance(src, TenderproSource) and src.supports_card
    assert "ПО" not in src.queries and "лицензии" in src.queries
