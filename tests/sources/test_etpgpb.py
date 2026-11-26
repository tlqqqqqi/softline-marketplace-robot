"""ЭТП ГПБ Торговый портал plugin: listing parse, cursor walk, card enrichment, gov transport."""

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from mprobot.config import Settings
from mprobot.core.models import LotCandidate, SourcePage
from mprobot.sources.base import TransportConfigError
from mprobot.sources.http import build_client
from mprobot.sources.platforms.etpgpb import DESCRIPTOR, LISTING_URL, EtpgpbSource, enrich
from mprobot.sources.registry import load_descriptors

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "etpgpb"
LISTING = (FIX / "listing-software.json").read_bytes()
MSK = timezone(timedelta(hours=3))


def _lots():
    return EtpgpbSource(None).parse(SourcePage(payload=LISTING, page_number=1))


def _msk(*a):
    return datetime(*a, tzinfo=MSK)


# registry number -> (amount, end_registration MSK, region) read off the raw rows by hand.
EXPECTED = {
    "1053988": (None, _msk(2026, 11, 30, 10), "Республика Крым"),
    "1053714": ("16829.99", _msk(2026, 12, 1, 8), "Саратовская область"),
    "1053645": (None, _msk(2026, 11, 27, 13), "Москва"),
    "1053536": ("447500", _msk(2026, 11, 30, 9), "Чувашская Республика"),
    "1053515": (None, _msk(2026, 12, 3, 0), "Краснодарский край"),
    "1053187": ("324000", _msk(2026, 11, 30, 8), "Самарская область"),
    "1048994": ("345620", _msk(2026, 11, 30, 15), "Свердловская область"),
    "1053049": ("600000", _msk(2026, 11, 30, 9), "Самарская область"),
    "1053048": ("600000", _msk(2026, 11, 30, 9), "Самарская область"),
    "1052993": (None, _msk(2026, 12, 1, 9), "Москва"),
    "1052981": ("360000", _msk(2026, 11, 27, 13, 15), "Самарская область"),
    "1052542": ("88370", _msk(2026, 11, 30, 5), "Республика Бурятия"),
    "1021671": (None, _msk(2026, 10, 13, 9), "Москва"),
    "1015740": (None, _msk(2026, 10, 9, 0), "Курганская область"),
    "1014821": ("57000", _msk(2026, 10, 11, 22), "Свердловская область"),
    "1021171": (None, _msk(2026, 10, 13, 0), "Москва"),
    "1020385": ("126646.67", _msk(2026, 10, 13, 11), "Республика Карелия"),
    "1020323": (None, _msk(2026, 10, 12, 9), "Москва"),
    "1020604": (None, _msk(2026, 10, 12, 0), "Московская область"),
    "1019584": (None, _msk(2026, 10, 9, 10), "Московская область"),
    "1019153": ("222522", _msk(2026, 10, 9, 11), "Республика Карелия"),
    "1017899": (None, _msk(2026, 10, 9, 12), "Москва"),
}


def test_listing_parses_every_real_lot_with_every_field():
    rows = {r["attributes"]["registry_number"]: r for r in json.loads(LISTING)["data"]}
    lots = _lots()
    assert lots.errors == 0
    assert {lot.external_id for lot in lots} == set(EXPECTED)
    for lot in lots:
        amount, deadline, region = EXPECTED[lot.external_id]
        a = rows[lot.external_id]["attributes"]
        assert lot.platform == "etpgpb"
        assert lot.url == "https://etpgpb.ru" + a["rebranding_truncated_path"]
        assert lot.url.startswith(f"https://etpgpb.ru/procedures/price_request/{lot.external_id}-")
        assert lot.title == " ".join(a["title"].split()) and lot.title
        assert lot.customer_name == a["company_name"]
        assert lot.customer_inn is None
        assert lot.region == region
        assert lot.nmc == (Decimal(amount) if amount else None)
        assert lot.nmc_with_vat is None
        assert lot.currency == ("RUB" if amount else None)
        assert lot.published_at is not None and lot.published_at < lot.kp_deadline
        assert lot.kp_deadline == deadline
        assert lot.procedure_type == "Ценовой запрос"
        assert lot.msp_only is None
        assert lot.items == () and lot.docs == ()
        assert lot.payment_text is lot.contract_text is lot.delivery_text is None
        assert lot.requirements_text is lot.kp_validity_text is None
        assert lot.raw == rows[lot.external_id]
        assert "title" in lot.evidence and "kp_deadline" in lot.evidence


def test_non_software_rows_are_skipped():
    data = json.loads(LISTING)
    data["data"][0]["attributes"]["title"] = "Поставка щебня"
    lots = EtpgpbSource(None).parse(SourcePage(payload=json.dumps(data).encode(), page_number=1))
    assert len(lots) == len(EXPECTED) - 1 and lots.errors == 0


CARDS = {
    "1053536": dict(
        customer="ГОСУДАРСТВЕННОЕ УНИТАРНОЕ ПРЕДПРИЯТИЕ ЧУВАШСКОЙ РЕСПУБЛИКИ БИОЛОГИЧЕСКИЕ ОЧИСТНЫЕ СООРУЖЕНИЯ",
        nmc="447500.00", vat=True, deadline=datetime(2026, 11, 30, 6, tzinfo=UTC),
        payment="согласно документации", delivery="Чувашская Республика, согласно документации",
        contract="Закупка в рамках 223ФЗ",
        items=[("Поставка дистрибутива СКЗИ", "1", "ШТ"), ("Услуга по предоставлению лицензии", "120", "УСЛ ЕД")],
        docs=["Извещение_документация_об_осуществлении_неконкурентной_закупка_для_СМПС.doc",
              "Техническое_задание.docx", "Проект_договора.doc", "Мониторинг.xlsx", "Приложение_Анкета.docx"],
        smp_hint=True),
    "1053714": dict(
        customer="МУНИЦИПАЛЬНОЕ АВТОНОМНОЕ УЧРЕЖДЕНИЕ ДОПОЛНИТЕЛЬНОГО ОБРАЗОВАНИЯ",
        nmc="16829.99", vat=True, deadline=datetime(2026, 12, 1, 5, tzinfo=UTC),
        payment="в соответствии с проектом договора", delivery="Саратовская область",
        contract="Закупка в рамках 223ФЗ",
        items=[('Право использования программы для ЭВМ "Контур.Экстерн"', "1", "ШТ"),
               ('Услуги по сопровождению программы для ЭВМ "Контур.Экстерн"', "1", "ШТ")],
        docs=["Извещение.docx"], smp_hint=False),
    "1053988": dict(
        customer="ПУБЛИЧНОЕ АКЦИОНЕРНОЕ ОБЩЕСТВО РОСТЕЛЕКОМ",
        nmc=None, vat=None, deadline=datetime(2026, 11, 30, 7, tzinfo=UTC),
        payment="Прошу в Цену товара включить доставку", delivery="Республика Крым, г. Симферополь",
        contract=None,
        items=[("Программное обеспечение Право использования платформы", "50", "ШТ")],
        docs=["Техническое_задание_Платформа_Secure_T_Awareness_Platform.docx",
              "Карточка_организации_ММ_2024_НОВАЯ.docx"], smp_hint=False),
}


@pytest.mark.parametrize("reg", sorted(CARDS))
def test_card_enrichment(reg):
    exp = CARDS[reg]
    lot = {x.external_id: x for x in _lots()}[reg]
    out = enrich(lot, (FIX / f"card-{reg}.html").read_text())
    assert out.customer_name.startswith(exp["customer"])
    assert out.customer_inn is None
    assert out.nmc == (Decimal(exp["nmc"]) if exp["nmc"] else None)
    assert out.nmc_with_vat is exp["vat"]
    assert out.currency == ("RUB" if exp["nmc"] else None)
    assert out.kp_deadline == exp["deadline"]
    assert out.payment_text.startswith(exp["payment"])
    assert out.delivery_text.startswith(exp["delivery"])
    assert out.contract_text == exp["contract"]
    assert out.procedure_type == "Ценовой запрос"
    assert out.msp_only is None
    assert [(i.name[: len(n)], i.qty, i.unit) for i, (n, _, _) in zip(out.items, exp["items"], strict=True)] == [
        (n, Decimal(q), u) for n, q, u in exp["items"]
    ]
    assert [d.name for d in out.docs] == exp["docs"]
    assert all(d.url.startswith("https://etp.gpb.ru/file/get/t/PriceOrderDocument/id/") for d in out.docs)
    assert ("msp_only" in out.evidence) is exp["smp_hint"]
    assert out.evidence["items"].source == "card" and out.evidence["items"].url == lot.url
    assert out.raw["card"]["fields"]["Номер закупки"] == reg
    if exp["vat"]:
        assert out.evidence["nmc_with_vat"].quote.startswith("Начальная цена с НДС: ")
        assert out.evidence["nmc"].quote == f"Начальная цена с НДС: {out.raw['card']['fields']['Начальная цена с НДС']}"
    else:
        assert "nmc_with_vat" not in out.evidence
        assert out.evidence.get("nmc") == lot.evidence.get("nmc")


def _row(**attrs):
    data = json.loads(LISTING)
    row = next(r for r in data["data"] if r["attributes"]["registry_number"] == "1053714")
    row["attributes"].update(attrs)
    (lot,) = EtpgpbSource(None).parse(SourcePage(payload=json.dumps({"data": [row]}).encode(), page_number=1))
    return lot


def test_currency_is_none_without_explicit_data():
    lot = _row(currency_name=None)
    assert lot.nmc == Decimal("16829.99") and lot.currency is None
    html = (FIX / "card-1053714.html").read_text().replace("Валюта", "Прочее").replace("₽", "")
    out = enrich(lot, html)
    assert out.nmc == Decimal("16829.99") and out.currency is None


def test_currency_from_rouble_sign_when_no_currency_field():
    html = (FIX / "card-1053714.html").read_text().replace("Валюта", "Прочее")
    out = enrich(_row(currency_name=None), html)
    assert out.currency == "RUB" and out.evidence["currency"].quote.endswith("₽")


def test_unstated_card_price_keeps_listing_price_quote():
    lot = _row()
    html = (FIX / "card-1053988.html").read_text()  # «Начальная цена с НДС: Не указано»
    out = enrich(lot, html)
    assert out.nmc == Decimal("16829.99") and out.nmc_with_vat is None
    assert out.evidence["nmc"] == lot.evidence["nmc"]


def test_off_list_and_relative_document_urls():
    lot = _row()
    html = (FIX / "card-1053714.html").read_text().replace(
        'href="https://etp.gpb.ru/file/get/t/PriceOrderDocument/id/1429215',
        'href="https://evil.example.com/file/get/t/PriceOrderDocument/id/1429215')
    html = html.replace("</body>", '<div class="procedureDocItem"><a href="/files/rel.pdf">rel.pdf</a></div></body>')
    out = enrich(lot, html)
    assert [(d.name, d.url) for d in out.docs] == [("rel.pdf", "https://etpgpb.ru/files/rel.pdf")]
    assert out.raw["dropped_docs"][0]["url"].startswith("https://evil.example.com/")
    assert "evil.example.com" in out.evidence["docs"].quote


@respx.mock
async def test_iter_pages_walks_queries_and_fetch_card():
    seen = []

    def listing(request):
        q = dict(request.url.params)
        seen.append((q["search"], q["page"]))
        assert q["procedure[section][0]"] == "trade_portal" and q["procedure[stage][0]"] == "accepting"
        return httpx.Response(200, json={"data": [], "meta": {"total_pages": 2 if q["search"] == "a" else 0}})

    respx.get(LISTING_URL).mock(side_effect=listing)
    lot = {x.external_id: x for x in _lots()}["1053988"]
    respx.get(lot.url).mock(return_value=httpx.Response(200, text=(FIX / "card-1053988.html").read_text()))
    async with httpx.AsyncClient() as client:
        source = EtpgpbSource(client, queries=("a", "b"))
        pages = [p async for p in source.iter_pages({})]
        assert seen == [("a", "1"), ("a", "2"), ("b", "1")]
        assert pages[-1].next_cursor == {"q": 2, "page": 1}
        out = await source.fetch_card(lot)
    assert len(out.items) == 1


def test_descriptor_is_gov_and_fails_closed_without_proxy():
    assert load_descriptors()["etpgpb"] is DESCRIPTOR
    assert DESCRIPTOR.transport == "gov" and {"etpgpb.ru", "etp.gpb.ru"} <= DESCRIPTOR.allowlist
    with pytest.raises(TransportConfigError):
        build_client(Settings(_env_file=None, gov_proxy_url=""), DESCRIPTOR)


def test_factory_builds_source():
    source = DESCRIPTOR.factory(Settings(_env_file=None), None)
    assert isinstance(source, EtpgpbSource) and isinstance(_lots()[0], LotCandidate)
