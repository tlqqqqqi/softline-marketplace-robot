# ruff: noqa: E501  (expected values copied verbatim from the captures)
"""ЕАТ «Берёзка»: open JSON listing behind the `__js_p_` shield, on captured answers.

search_licenziya.json / search_po.json: live 2026-11-27 (words «лицензия», «программное
обеспечение»). search_stol.json / search_qty_undefined.json / search_empty.json and
shield_challenge.html: earlier captures of the same API (old-style hidden lots, undefined qty).
"""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import LotItem, SourcePage
from mprobot.sources.base import ParseDriftError
from mprobot.sources.platforms.agregatoreat import API_HOST, DESCRIPTOR, SEARCH_URL, AgregatoreatSource
from mprobot.sources.registry import load_descriptors
from mprobot.sources.shields.eat import USER_AGENT, EatShieldError

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "agregatoreat"
CHALLENGE = (FIX / "shield_challenge.html").read_bytes()
LICENZIYA = (FIX / "search_licenziya.json").read_bytes()


def _page(name: str) -> SourcePage:
    return SourcePage(payload=(FIX / name).read_bytes(), page_number=1)


def _src(client=None, queries=("лицензия",)) -> AgregatoreatSource:
    return AgregatoreatSource(client, queries=queries, wait=wait_none())


def _lots(name: str) -> dict:
    return {lot.external_id: lot for lot in _src().parse(_page(name))}


def test_live_software_listing_parses_every_lot():
    parsed = _src().parse(_page("search_licenziya.json"))
    assert len(parsed) == 17 and parsed.errors == 0
    visible = [lot for lot in parsed if not lot.raw["hidden"]]
    assert len(visible) == 13
    for lot in visible:
        assert lot.platform == "agregatoreat"
        assert lot.url == f"https://agregatoreat.ru/purchases/announcement/{lot.external_id}"
        assert lot.customer_name and lot.customer_inn and lot.customer_inn.isdigit()
        assert lot.nmc is not None and lot.currency == "RUB"
        assert lot.items and all(isinstance(i, LotItem) for i in lot.items)
        assert lot.kp_deadline is not None and lot.kp_deadline.tzinfo is not None
        assert lot.published_at is not None and lot.msp_only is False


def test_visible_lot_every_field():
    lot = _lots("search_licenziya.json")["d99207ae-7bb4-49d6-b988-b79658d2d02e"]
    assert lot.title == "ПРЕДОСТАВЛЕНИЕ ПРАВА ИСПОЛЬЗОВАНИЯ ПРОГРАММНОГО ОБЕСПЕЧЕНИЯ"
    assert lot.customer_name == "ФЕДЕРАЛЬНОЕ ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ НАУКИ ИНСТИТУТ ЯЗЫКОЗНАНИЯ РОССИЙСКОЙ АКАДЕМИИ НАУК"
    assert lot.customer_inn == "7704068008"
    assert lot.region == "г Москва"
    assert lot.nmc == Decimal("24100.00") and lot.currency == "RUB"
    assert lot.nmc_with_vat is None  # the API states no VAT flag
    # naive API time is UTC (checked against the card's «по МСК» earlier)
    assert lot.published_at == datetime(2026, 11, 27, 9, 8, 11, 995340, tzinfo=UTC)
    assert lot.kp_deadline == datetime(2026, 11, 30, 9, 8, 0, 4723, tzinfo=UTC)
    assert lot.procedure_type == "Закупка малого объёма (44-ФЗ)"
    assert lot.msp_only is False
    assert lot.items == (
        LotItem(name='Услуги по сопровождению программы для ЭВМ "Контур.Экстерн" (техническая поддержка в виде абонентского обслуживания) по тарифному плану "Бюджетник плюс" на 12 месяцев (Москва)',
                qty=Decimal("1"), unit="шт", unit_price=Decimal("5118.39"), okpd2="58.29.50.000"),
        LotItem(name='Право использования программы для ЭВМ "Контур.Экстерн" по тарифному плану "Бюджетник плюс" на 12 месяцев, с применением встроенных в сертификат/ключевой контейнер СКЗИ "КриптоПро CSP" (Москва)',
                qty=Decimal("1"), unit="шт", unit_price=Decimal("16781.61"), okpd2="58.29.50.000"),
        LotItem(name='Право использования программы для ЭВМ "Контур.Экстерн", лицензия для дополнительного пользователя "Базовая"',
                qty=Decimal("1"), unit="УСЛ ЕД", unit_price=Decimal("2200.00"), okpd2="58.29.50.000"),
    )
    assert lot.delivery_text == "г Москва, Большой Кисловский пер, д 1 стр 1; срок поставки: 5 дн."
    assert lot.requirements_text.startswith("Договор заключается по форме Правообладателя.")
    assert lot.docs == ()
    assert lot.raw["trade_number"] == "200909204126100043" and lot.raw["kpp"] == "770401001"
    assert lot.raw["hidden"] is False
    assert lot.evidence["nmc"].quote == "price: 24100.0"
    assert lot.evidence["kp_deadline"].quote == "applicationFillingEndDate: 2026-11-30T09:08:00.004723 (UTC)"


def test_delivery_by_date_and_dash_descriptions_dropped():
    lot = _lots("search_licenziya.json")["e6773585-371e-4285-ac10-336fa070963f"]
    assert lot.title == "закупка программного обеспечения"
    assert lot.customer_inn == "4347027870"
    assert lot.delivery_text == "Кировская обл, г Киров, ул Шинников, д 33а; поставка до 16.12.2026"
    assert lot.requirements_text is None  # every item description is "-"
    assert len(lot.items) == 5 and lot.items[1].name.startswith("Сертифицированный дистрибутив Kaspersky")
    assert lot.items[1].unit_price == Decimal("1700.00")


def test_hidden_lot_keeps_its_open_subject_and_dates_only():
    lot = _lots("search_licenziya.json")["c7acacd4-ca22-4e23-8604-6e7db07b2ae8"]
    assert lot.title.startswith("Простая неисключительная лицензия на использование Базы данных")
    assert lot.raw["hidden"] is True
    assert lot.customer_name is None and lot.customer_inn is None
    assert lot.nmc is None and lot.currency is None and lot.items == ()
    assert lot.kp_deadline == datetime(2026, 11, 27, 9, 44, 0, 597893, tzinfo=UTC)
    assert lot.delivery_text == "г Ульяновск"
    assert lot.procedure_type == "Закупка малого объёма (44-ФЗ)"


def test_undefined_quantity_stays_unknown():
    (lot,) = _src().parse(_page("search_qty_undefined.json"))
    assert lot.nmc == Decimal("500000.00")
    assert lot.items and all(item.qty is None for item in lot.items)
    assert lot.items[0].unit_price == Decimal("2600.00")


def test_old_style_hidden_lots_without_subject_are_skipped_not_errors():
    parsed = _src().parse(_page("search_stol.json"))
    rows = json.loads((FIX / "search_stol.json").read_bytes())["items"]
    without_subject = [r for r in rows if r.get("hideDetailsForUnauthorized") and not r.get("subject")]
    assert without_subject and parsed.errors == 0
    assert len(parsed) == len(rows) - len(without_subject)


def test_empty_envelope_is_an_honest_zero():
    assert list(_src().parse(_page("search_empty.json"))) == []


@pytest.mark.parametrize("payload", [
    b"not json",
    b'{"foo": 1}',
    b'{"items": [], "totalCount": 0, "errors": ["x"], "isFail": true}',
    b'{"items": [], "totalCount": 5, "errors": [], "isFail": false}',
])
def test_drift_is_loud(payload):
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=payload, page_number=1))


def test_challenge_body_in_parse_is_a_shield_error():
    with pytest.raises(EatShieldError):
        _src().parse(SourcePage(payload=CHALLENGE, page_number=1))


def _challenge_response() -> httpx.Response:
    return httpx.Response(200, content=CHALLENGE, headers={"Set-Cookie": "__js_p_=150,21600,0,0,0; Path=/"})


@respx.mock
async def test_shield_solved_once_on_the_api_host_then_data():
    seen: list[httpx.Request] = []

    def platform(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        cookie = request.headers.get("cookie", "")
        if "__jhash_=250" not in cookie:  # get_jhash(150) == 250, accepted live 2026-11-27
            return _challenge_response()
        if "__hash_=" not in cookie:
            return httpx.Response(307, headers={"Set-Cookie": "__hash_=abc; Path=/", "Location": SEARCH_URL})
        return httpx.Response(200, content=LICENZIYA)

    respx.post(SEARCH_URL).mock(side_effect=platform)
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client).iter_pages({})]
    assert len(pages) == 1 and pages[0].payload == LICENZIYA
    assert pages[0].next_cursor == {"i": 0}
    assert len(seen) == 3  # challenge -> solved retry gets 307 (second layer) -> data
    last = seen[-1]
    assert last.url.host == API_HOST
    assert last.headers["user-agent"] == USER_AGENT
    cookie = last.headers["cookie"]
    assert "__js_p_=150,21600,0,0,0" in cookie and "__jua_=Mozilla%2F5.0%20" in cookie
    body = json.loads(last.content)
    assert body["searchText"] == "лицензия" and body["lotStates"] == [1, 2] and body["isEatOnly"] is True
    assert body["size"] == 100


@respx.mock
async def test_shield_that_keeps_challenging_fails_after_one_solve_and_one_retry():
    route = respx.post(SEARCH_URL).mock(side_effect=lambda request: _challenge_response())
    async with httpx.AsyncClient() as client:
        with pytest.raises(EatShieldError, match="one solve"):
            [p async for p in _src(client).iter_pages({})]
    assert route.call_count == 2


@respx.mock
async def test_cursor_rotates_through_the_words():
    respx.post(SEARCH_URL).mock(return_value=httpx.Response(200, content=LICENZIYA))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензия", "антивирус", "Kaspersky")).iter_pages({"i": 1})]
    assert [p.next_cursor for p in pages] == [{"i": 2}, {"i": 0}]


def test_descriptor_and_registry():
    assert DESCRIPTOR.id == "agregatoreat" and DESCRIPTOR.transport == "ru"
    assert DESCRIPTOR.allowlist == frozenset({API_HOST})
    assert load_descriptors()["agregatoreat"] is DESCRIPTOR
    source = DESCRIPTOR.factory(None, None)
    assert isinstance(source, AgregatoreatSource)
    assert "ПО" not in source.queries and "лицензия" in source.queries
