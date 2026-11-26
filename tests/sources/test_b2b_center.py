"""B2B-Center plugin: guest market-search listing, one page per query word, listing-only."""

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import respx

from mprobot.core.models import SourcePage
from mprobot.sources.platforms.b2b_center import DESCRIPTOR, LISTING_URL, B2bCenterSource
from mprobot.sources.registry import load_descriptors

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "b2b_center"
LISTING = (FIX / "listing-licenzii.json").read_bytes()
MSK = timezone(timedelta(hours=3))


def _parse(payload: bytes):
    return B2bCenterSource(None).parse(SourcePage(payload=payload, page_number=1))


def _msk(*a):
    return datetime(*a, tzinfo=MSK)


# trade_id -> (customer, region, published MSK, deadline MSK, title prefix) read off the raw rows by hand.
EXPECTED = {
    "4699136": ('ООО "АИМ МЕНЕДЖМЕНТ"', None, _msk(2026, 11, 26, 17, 40), _msk(2026, 12, 2, 12),
                "Поставка лицензий ПО: «Платформа nanoCAD»"),
    "4698724": ('ПАО "АК БАРС" БАНК', "Республика Татарстан (Татарстан)", _msk(2026, 11, 26, 15, 9),
                _msk(2026, 12, 4, 15), "Предоставление права использования лицензий ПМБР"),
    "4699164": ('АО "РЕНКАП БАНК"', "г. Москва", _msk(2026, 11, 26, 17, 27), _msk(2026, 12, 1, 17),
                "Закупка лицензий Security Vision SOAR"),
    "4697743": ('КАО "Азот"', "Кемеровская область", _msk(2026, 11, 26, 9, 23), _msk(2026, 12, 3, 10),
                "Программное обеспечение Positive Technologies"),
    "4698347": ('АО "МЕДИЦИНА"', "г. Москва", _msk(2026, 11, 26, 12, 45), _msk(2026, 12, 4, 12),
                "Приобретение OneBridge"),
    "4697809": ('ООО "ЗАВОД НАРТИС"', "Вологодская область", _msk(2026, 11, 26, 10, 1), _msk(2026, 12, 3, 10, 26),
                "Закупка средств криптографической защиты"),
    "4698344": ('АО "МЕДИЦИНА"', "г. Москва", _msk(2026, 11, 26, 12, 42), _msk(2026, 12, 4, 12),
                "Приобретение и продление ПО Visiology"),
    "4695868": ('АО "УРАЛЬСКАЯ СТАЛЬ"', "Оренбургская область", _msk(2026, 11, 25, 12, 25), _msk(2026, 12, 9, 12),
                "Предоставление прав на использование Программ"),
    "4687431": ('ПАО "НЛМК"', "Липецкая область", _msk(2026, 11, 25, 10, 45), _msk(2026, 11, 30, 11),
                "Закупка лицензии FASTREPORT"),
    "4696809": ('ПАО "КОРПОРАТИВНЫЙ ЦЕНТР ИКС 5"', "г. Москва", _msk(2026, 11, 25, 15, 26), _msk(2026, 12, 2, 18),
                "Закупка Лицензии CodeScoring"),
    "4696548": ('АО "ХОЛДИНГ ЭРСО"', "Республика Башкортостан", _msk(2026, 11, 25, 13, 31), _msk(2026, 11, 30, 12),
                "Подготовка пакета документов"),
    "4697289": ('ООО "ЛЕ МОНЛИД"', "Алтайский край", _msk(2026, 11, 25, 21, 43), _msk(2026, 11, 29, 23, 12),
                "Барнаул _ Согласование и Бурение"),
    "4695984": ("ПАО Московская Биржа", "г. Москва", _msk(2026, 11, 25, 10, 48), _msk(2026, 12, 2, 14),
                "Продление текущих и закупка новых лицензий Dr.Web"),
    "4694911": ("ПАО «МОСКОВСКИЙ КРЕДИТНЫЙ БАНК»", "г. Москва", _msk(2026, 11, 24, 15, 25), _msk(2026, 12, 1, 16),
                "Выбор поставщика лицензий"),
    "4695130": ("ПАО «МОСКОВСКИЙ КРЕДИТНЫЙ БАНК»", "г. Москва", _msk(2026, 11, 24, 16, 28), _msk(2026, 12, 1, 15),
                "Лицензии для системы сбора"),
    "4694828": ('ООО "ДОМАШНИЙ ИНТЕРЬЕР"', "г. Москва", _msk(2026, 11, 24, 14, 59), _msk(2026, 12, 1, 23),
                "Процедура выбора компании"),
    "4691253": ("АО ЦВ ПРОТЕК", "г. Москва", _msk(2026, 11, 24, 12, 13), _msk(2026, 12, 1, 15),
                "Продление лицензии SIEM системы KUMA"),
    "4692316": ('АО "ТАНДЕР"', "Краснодарский край", _msk(2026, 11, 23, 13, 25), _msk(2026, 11, 30, 15),
                "Мониторинг. Лицензии OpenAI GPT"),
    "4692035": ('ООО "УК "МАКСАВИТ"', "Нижегородская область", _msk(2026, 11, 23, 10, 20), _msk(2026, 12, 1, 12),
                "Выбор поставщика на поставку лицензии"),
}


def test_listing_parses_every_real_lot_with_every_field():
    rows = {str(r["trade_id"]): r for r in json.loads(LISTING)["trades"]}
    lots = _parse(LISTING)
    assert lots.errors == 0
    # 4699157 is tagged 1381 (not ПО) and its title names no software: skipped
    assert {lot.external_id for lot in lots} == set(EXPECTED)
    for lot in lots:
        customer, region, published, deadline, prefix = EXPECTED[lot.external_id]
        row = rows[lot.external_id]
        assert lot.platform == "b2b_center"
        assert lot.url == "https://www.b2b-center.ru" + row["url"].split("#")[0]
        assert lot.url.endswith(f"/tender-{lot.external_id}/")
        assert lot.title.startswith(prefix) and "<mark>" not in lot.title and "&laquo;" not in lot.title
        assert lot.customer_name == customer
        assert lot.customer_inn is None
        assert lot.region == region
        assert lot.nmc is None and lot.currency is None  # «Без указания цены»
        assert lot.nmc_with_vat is None
        assert lot.published_at == published
        assert lot.kp_deadline == deadline
        assert lot.procedure_type == "Торговая процедура"
        assert lot.msp_only is None
        assert lot.items == () and lot.docs == ()
        assert "зарегистрированным" in lot.evidence["docs"].quote
        assert lot.evidence["items"].quote.startswith("Позиции: ")
        assert lot.payment_text is lot.contract_text is lot.requirements_text is None
        assert lot.delivery_text is lot.kp_validity_text is None
        assert lot.raw == row and "tags_list" in lot.raw and "is_simple_purchase" in lot.raw


def _utc(*a):
    return datetime(*a, tzinfo=UTC)


# trade_id -> date_actual converted from MSK to UTC by hand; every row says «Без указания цены».
SECOND_DEADLINES_UTC = {
    "4697743": _utc(2026, 12, 3, 7), "4698506": _utc(2026, 12, 3, 12), "4698347": _utc(2026, 12, 4, 9),
    "4698344": _utc(2026, 12, 4, 9), "4698724": _utc(2026, 12, 4, 12), "4698801": _utc(2026, 12, 3, 15),
    "4694223": _utc(2026, 12, 3, 9), "4697809": _utc(2026, 12, 3, 7, 26), "4699030": _utc(2026, 12, 3, 15),
    "4699136": _utc(2026, 12, 2, 9), "4699164": _utc(2026, 12, 1, 14), "4696809": _utc(2026, 12, 2, 15),
    "4695868": _utc(2026, 12, 9, 9), "4696467": _utc(2026, 12, 4, 9), "4695922": _utc(2026, 12, 1, 13),
    "4687431": _utc(2026, 11, 30, 8), "4693260": _utc(2026, 12, 9, 12), "4694126": _utc(2026, 12, 2, 12),
    "4695818": _utc(2026, 12, 4, 9), "4695956": _utc(2026, 12, 7, 9),
}


def test_second_capture_exact_prices_and_deadlines():
    lots = _parse((FIX / "listing-programmnoe-obespechenie.json").read_bytes())
    assert lots.errors == 0
    assert {lot.external_id: lot.kp_deadline for lot in lots} == SECOND_DEADLINES_UTC
    for lot in lots:
        assert lot.nmc is None and lot.currency is None and lot.evidence["nmc"].quote == "price: Без указания цены"
        assert lot.published_at is not None and lot.published_at < lot.kp_deadline
        assert lot.procedure_type == "Торговая процедура"


def test_customer_and_region_have_evidence():
    for lot in _parse(LISTING):
        assert lot.evidence["customer_name"].quote == f"org_name_short: {lot.raw['org_name_short']}"
        if lot.region:
            assert lot.evidence["region"].quote == f"region: {lot.raw['region']}"
        else:
            assert "region" not in lot.evidence


def test_procedure_type_only_from_explicit_boolean():
    row = json.loads(LISTING)["trades"][0]
    for value, expected in ((True, "Простая закупка"), (False, "Торговая процедура"), (None, None), ("1", None)):
        (lot,) = _parse(json.dumps({"trades": [dict(row, is_simple_purchase=value)]}).encode())
        assert lot.procedure_type == expected
        assert ("procedure_type" in lot.evidence) is (expected is not None)
    bare = {k: v for k, v in row.items() if k != "is_simple_purchase"}
    (lot,) = _parse(json.dumps({"trades": [bare]}).encode())
    assert lot.procedure_type is None


def test_price_and_simple_purchase_are_mapped():
    data = json.loads(LISTING)
    row = dict(data["trades"][0], price="341 600,00&nbsp;<span>₽</span>", is_simple_purchase=True)
    (lot,) = _parse(json.dumps({"trades": [row]}).encode())
    assert lot.nmc == Decimal("341600.00") and lot.currency == "RUB"
    assert lot.procedure_type == "Простая закупка"


@respx.mock
async def test_iter_pages_one_page_per_query_word():
    seen = []

    def listing(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, content=LISTING)

    respx.get(LISTING_URL).mock(side_effect=listing)
    async with httpx.AsyncClient() as client:
        source = B2bCenterSource(client, queries=("a", "b", "c"))
        pages = [p async for p in source.iter_pages({"q": 1})]
    assert seen == [{"query": "b", "tab": "actual"}, {"query": "c", "tab": "actual"}]
    assert [p.next_cursor for p in pages] == [{"q": 2}, {"q": 3}]


def test_descriptor():
    assert load_descriptors()["b2b_center"] is DESCRIPTOR
    assert DESCRIPTOR.transport == "direct" and DESCRIPTOR.allowlist == {"www.b2b-center.ru"}
    assert not B2bCenterSource.supports_card
