"""Мосрег plugin: listing parse, cursor walk, card enrichment - on real captured responses."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from mprobot.core.models import SourcePage
from mprobot.sources.platforms.mosreg import (
    API,
    DESCRIPTOR,
    LISTING_URL,
    MosregSource,
    card_url,
    enrich,
)
from mprobot.sources.registry import load_descriptors

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "mosreg"
LISTING = (FIX / "listing-licenzii.json").read_bytes()


def _lots():
    return MosregSource(None).parse(SourcePage(payload=LISTING, page_number=1))


def _utc(*a):
    return datetime(*a, tzinfo=UTC)


# id -> (nmc, deadline UTC, msp_only, source platform) read off the raw API rows by hand.
LISTING_EXPECTED = {
    "3799102": ("18800", _utc(2026, 11, 27, 7, 30, 10, 370000), False, "ЕАСУЗ 44"),
    "3804356": ("270000", _utc(2026, 11, 27, 7, 50), False, "ЕАСУЗ 44"),
    "3803062": ("56000", _utc(2026, 11, 27, 8, 51), False, "ЕАСУЗ 44"),
    "3804644": ("114368", _utc(2026, 11, 27, 9, 19), False, "ЕАСУЗ 44"),
    "3801670": ("313640", _utc(2026, 11, 27, 9, 35), False, "ЕАСУЗ 44"),
    "3803337": ("119833.40", _utc(2026, 11, 27, 10, 49), True, "ЕАСУЗ 223"),
    "3803459": ("432747.33", _utc(2026, 11, 27, 11, 49), True, "ЕАСУЗ 223"),
    "3800452": ("312000", _utc(2026, 11, 27, 12, 33, 12, 510000), False, "ЕАСУЗ 44"),
    "3805170": ("11467.80", _utc(2026, 11, 27, 14, 5), False, "ЕАСУЗ 44"),
    "3802141": ("599760", _utc(2026, 11, 27, 14, 17, 49, 207000), False, "ЕАСУЗ 44"),
    "3805208": ("56000", _utc(2026, 11, 27, 14, 20, 10, 147000), False, "Портал поставщиков"),
    "3805239": ("120215", _utc(2026, 11, 30, 9, 4), False, "ЕАСУЗ 44"),
    "3803399": ("191120", _utc(2026, 11, 30, 11, 19), False, "ЕАСУЗ 44"),
    "3800802": ("254400", _utc(2026, 11, 30, 11, 23, 16, 693000), False, "ЕАСУЗ 223"),
    "3803448": ("50000", _utc(2026, 11, 30, 11, 35), False, "ЕАСУЗ 44"),
    "3800229": ("230600", _utc(2026, 11, 30, 12, 17, 29, 777000), False, "ЕАСУЗ 44"),
    "3803683": ("207292.67", _utc(2026, 11, 30, 13, 28), False, "ЕАСУЗ 223"),
    "3799211": ("246000", _utc(2026, 12, 2, 13, 19, 0, 30000), False, "ЕАСУЗ 44"),
    "3799213": ("41000", _utc(2026, 12, 2, 13, 19, 0, 30000), False, "ЕАСУЗ 44"),
}


def test_listing_parses_every_real_lot_with_every_field():
    rows = {str(r["Id"]): r for r in json.loads(LISTING)["invdata"]}
    lots = _lots()
    assert lots.errors == 0
    assert {lot.external_id for lot in lots} == set(LISTING_EXPECTED)
    for lot in lots:
        nmc, deadline, msp, src = LISTING_EXPECTED[lot.external_id]
        row = rows[lot.external_id]
        assert lot.platform == "mosreg"
        assert lot.url == f"https://market.mosreg.ru/Trade/ViewTrade/{lot.external_id}"
        assert lot.title == row["TradeName"].strip() and lot.title
        assert lot.customer_name == row["CustomerFullName"]
        assert lot.customer_inn is None  # listing has no INN
        assert lot.region is None and "region" not in lot.evidence  # listing has no region field
        assert lot.nmc == Decimal(nmc)
        assert lot.nmc_with_vat is None
        assert lot.currency == "RUB"
        assert lot.published_at is not None and lot.published_at < lot.kp_deadline
        assert lot.kp_deadline == deadline
        assert lot.procedure_type == f"Закупка малого объема ({src})"
        assert lot.msp_only is msp
        assert lot.items == () and lot.docs == ()
        assert lot.payment_text is lot.contract_text is lot.requirements_text is None
        assert lot.delivery_text is lot.kp_validity_text is None
        assert lot.raw == row
        assert set(lot.evidence) >= {"title", "nmc", "kp_deadline", "msp_only"}


def test_non_software_rows_are_skipped_not_errors():
    data = json.loads(LISTING)
    data["invdata"][0]["TradeName"] = "Поставка бумаги офисной"
    lots = MosregSource(None).parse(SourcePage(payload=json.dumps(data).encode(), page_number=1))
    assert len(lots) == len(LISTING_EXPECTED) - 1 and lots.errors == 0


def test_unpriced_row_has_no_nmc():
    data = json.loads(LISTING)
    data["invdata"] = [dict(data["invdata"][0], IsInitialPriceDefined=False)]
    (lot,) = MosregSource(None).parse(SourcePage(payload=json.dumps(data).encode(), page_number=1))
    assert lot.nmc is None and lot.currency is None


# id -> (МЦК, deadline UTC, region) transcribed by hand from each card's HTML.
CARD_FACTS = {
    "3789099": ("23071.63", _utc(2026, 11, 27, 12, 6, 30, 273000), "Московская область"),
    "3799211": ("246000.00", _utc(2026, 12, 2, 13, 19, 0, 30000), "Московская область"),
    "3800802": ("254400.00", _utc(2026, 11, 30, 11, 23, 16, 693000), "Московская область"),
    "3803337": ("119833.40", _utc(2026, 11, 27, 10, 49), "Московская область"),
    "3803404": ("24500.00", _utc(2026, 11, 30, 11, 28, 50, 937000), "Московская область"),
    "3803448": ("50000.00", _utc(2026, 11, 30, 11, 35), "Московская область"),
    "3803683": ("207292.67", _utc(2026, 11, 30, 13, 28), "Московская область"),
    "3805170": ("11467.80", _utc(2026, 11, 27, 14, 5), "Московская область"),
    "3805208": ("56000.00", _utc(2026, 11, 27, 14, 20, 10, 147000), "Москва"),
    "3805239": ("120215.00", _utc(2026, 11, 30, 9, 4), "Московская область"),
}

# id -> (inn, smp badge, contract source, n docs, [(item name prefix, qty, unit, unit price)])
CARD_EXPECTED = {
    "3789099": ("5022030985", True, "ЕАСУЗ 223", 7, [
        ("SC-309-Prime-1-add-Lic-NVS(1n). Передача", "2", "Штука", "2426.67"),
        ("SC-29-Client-5-Win-T-G2.", "2", "Штука", "980.95"),
        ("SC-309-Prime-1-add-Lic-PM(1n)-T-G2.", "2", "Штука", "508.10"),
        ("SC-29-Client-5-Win. Передача", "2", "Штука", "4685.34"),
        ("SC-309-Prime-1-add-Lic-PM(1n). Передача", "2", "Штука", "2426.67"),
        ("SC-309-Prime-1-add-Lic-NVS(1n)-T-G2.", "2", "Штука", "508.10")]),
    "3799211": ("5009067190", False, "ЕАСУЗ 44", 4, [
        ("Оказание услуг по передаче права использования", "50", "Условная единица", "4920")]),
    "3800802": ("5017067757", False, "ЕАСУЗ 223", 6, [
        ("пешие работники", "600", "Условная единица", "260"),
        ("транспорт", "120", "Условная единица", "820")]),
    "3803337": ("5024191963", True, "ЕАСУЗ 223", 7, [
        ("Оказание услуг по предоставлению прав использования программы", "20", "Условная единица", "5991.67")]),
    "3803404": ("5024139667", False, "ЕАСУЗ 44", 5, [
        ('Право использования программы для ЭВМ "Контур.Экстерн", лицензия', "1", "Штука", "2200"),
        ('Право использования программы для ЭВМ "Контур.Экстерн" по тарифному', "1", "Штука", "16015.33"),
        ('Право использования программы для ЭВМ "Контур.Экстерн", сервис', "1", "Штука", "1400"),
        ("Услуги по сопровождению программы", "1", "Условная единица", "4884.67")]),
    "3803448": ("5035027683", False, "ЕАСУЗ 44", 5, [
        ("Передача неисключительных прав использования электронной базы", "1", "Условная единица", "50000")]),
    "3803683": ("5070000719", False, "ЕАСУЗ 223", 5, [
        ("Услуги по предоставлению лицензий", "1", "Условная единица", "207292.67")]),
    "3805170": ("5022035006", False, "ЕАСУЗ 44", 5, [
        ("Kaspersky Standard (защита 5 устройств на 1 год)", "3", "Штука", "3822.60")]),
    "3805208": ("7723322637", False, "Портал поставщиков", 2, [
        ('Предоставление продления простой неисключительной лицензии "Передовые', "4", "Штука", "14000")]),
    "3805239": ("5011029071", False, "ЕАСУЗ 44", 5, [
        ("Предоставление (продление) неисключительного права", "1", "Условная единица", "120215")]),
}


@pytest.mark.parametrize("trade_id", sorted(CARD_EXPECTED))
def test_card_enrichment_fills_every_card_field(trade_id):
    by_id = {lot.external_id: lot for lot in _lots()}
    if trade_id not in by_id:  # 3789099 closed before the listing capture: build a minimal listing lot
        from mprobot.core.models import LotCandidate
        by_id[trade_id] = LotCandidate(platform="mosreg", external_id=trade_id, url=card_url(trade_id), title="t")
    lot = by_id[trade_id]
    html = (FIX / f"card-{trade_id}.html").read_text()
    docs = json.loads((FIX / f"docs-{trade_id}.json").read_text())
    inn, smp, src, n_docs, items = CARD_EXPECTED[trade_id]

    out = enrich(lot, html, docs)

    assert out.customer_inn == inn
    assert out.customer_name and out.evidence["customer_name"].source == "card"
    nmc, deadline, region = CARD_FACTS[trade_id]
    assert out.nmc == Decimal(nmc) and out.kp_deadline == deadline
    assert out.region == region
    assert out.evidence["region"].quote.startswith("Адрес места нахождения: ")
    # the badge proves a restriction; its absence keeps the listing value
    assert out.msp_only is (True if smp else lot.msp_only)
    for item in out.items:
        assert f"{item.unit_price}" in out.evidence["items"].quote
        if item.okpd2:
            assert f"ОКПД2 {item.okpd2}" in out.evidence["items"].quote
    assert out.contract_text.startswith(f"Платформа источник: {src}; Плановая дата заключения договора: ")
    assert out.nmc is not None and out.currency == "RUB"
    assert out.kp_deadline is not None and out.kp_deadline.tzinfo is not None
    assert out.payment_text is None and "проект контракта" in out.evidence["payment_text"].quote
    assert len(out.docs) == n_docs
    hosts = ("https://easuz.mosreg.ru/", "https://api.zakupki.mos.ru/")
    assert all(d.url.startswith(hosts) and d.name for d in out.docs)
    assert len(out.items) == len(items)
    for item, (prefix, qty, unit, price) in zip(out.items, items, strict=True):
        assert item.name.startswith(prefix)
        assert item.qty == Decimal(qty)
        assert item.unit == unit
        assert item.unit_price == Decimal(price)
    assert out.evidence["customer_inn"].source == "card"
    assert out.evidence["customer_inn"].url == card_url(trade_id)
    assert out.raw["card"]["fields"]["ИНН"] == inn


def test_card_values_for_kaspersky_lot():
    lot = {x.external_id: x for x in _lots()}["3805170"]
    out = enrich(lot, (FIX / "card-3805170.html").read_text(), json.loads((FIX / "docs-3805170.json").read_text()))
    assert out.customer_name == 'МУНИЦИПАЛЬНОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ МОЛОДЕЖНОЙ ПОЛИТИКИ МОЛОДЕЖНЫЙ ЦЕНТР "РУСЬ"'
    assert out.nmc == Decimal("11467.80")
    assert out.kp_deadline == _utc(2026, 11, 27, 14, 5)
    assert out.contract_text == ("Платформа источник: ЕАСУЗ 44; Плановая дата заключения договора: 30.11.2026; "
                                 "р/н лота позиции плана-графика ЕАСУЗ: 333346-26")
    assert out.docs[0].name == "Декларация.docx"
    assert "dropped_docs" not in out.raw


def test_card_without_smp_badge_keeps_listing_msp_value():
    lot = {x.external_id: x for x in _lots()}["3803337"]  # listing IsSmp: true
    html = (FIX / "card-3805170.html").read_text()  # a card with no СМП badge
    out = enrich(lot, html, [])
    assert out.msp_only is True and out.evidence["msp_only"] == lot.evidence["msp_only"]


def test_card_without_address_has_no_region():
    lot = {x.external_id: x for x in _lots()}["3805170"]
    html = (FIX / "card-3805170.html").read_text().replace("Адрес места нахождения", "Что-то другое")
    out = enrich(lot, html, [])
    assert out.region is None and "region" not in out.evidence


def test_off_list_and_relative_document_urls():
    lot = {x.external_id: x for x in _lots()}["3805170"]
    docs = json.loads((FIX / "docs-offlist.json").read_text())
    out = enrich(lot, (FIX / "card-3805170.html").read_text(), docs)
    assert [(d.name, d.url) for d in out.docs] == [
        ("Декларация.docx", "https://easuz.mosreg.ru/file/1.docx"),
        ("relative.pdf", "https://market.mosreg.ru/files/2.pdf"),
    ]
    assert [d["url"] for d in out.raw["dropped_docs"]] == [
        "https://evil.example.com/x.exe", "http://easuz.mosreg.ru/plain.doc", "https://easuz.mosreg.ru.evil.ru/y.doc",
    ]
    assert "evil.example.com" in out.evidence["docs"].quote


@respx.mock
async def test_iter_pages_walks_queries_and_pages_and_fetch_card():
    bodies = []

    def listing(request):
        body = json.loads(request.content)
        bodies.append((body["tradeName"], body["page"]))
        assert body["tradeState"] == "15" and body["filterPriceMin"] == ""
        return httpx.Response(200, json={"totalpages": 2 if body["tradeName"] == "a" else 1,
                                         "currpage": body["page"], "invdata": []})

    respx.post(LISTING_URL).mock(side_effect=listing)
    async with httpx.AsyncClient() as client:
        source = MosregSource(client, queries=("a", "b"))
        pages = [p async for p in source.iter_pages({})]
        assert bodies == [("a", 1), ("a", 2), ("b", 1)]
        assert [p.next_cursor for p in pages] == [{"q": 0, "page": 2}, {"q": 1, "page": 1}, {"q": 2, "page": 1}]
        bodies.clear()
        [p async for p in source.iter_pages({"q": 1, "page": 1})]
        assert bodies == [("b", 1)]

        card_html = (FIX / "card-3805170.html").read_text()
        respx.get(card_url("3805170")).mock(return_value=httpx.Response(200, text=card_html))
        respx.get(f"{API}/api/Trade/3805170/GetTradeDocuments").mock(
            return_value=httpx.Response(200, content=(FIX / "docs-3805170.json").read_bytes()))
        lot = {x.external_id: x for x in _lots()}["3805170"]
        out = await source.fetch_card(lot)
        assert out.customer_inn == "5022035006" and len(out.items) == 1


def test_descriptor_is_registered_direct():
    assert load_descriptors()["mosreg"] is DESCRIPTOR
    assert DESCRIPTOR.transport == "direct" and "api.market.mosreg.ru" in DESCRIPTOR.allowlist


def test_region_from_address_city_vs_oblast():
    from mprobot.sources.platforms.mosreg import region_from_address

    assert region_from_address("108811, г. Московский, г. Москва, ул. Хабарова, 2") == "Москва"
    assert region_from_address("101000, Москва г, Тверская ул, 1") == "Москва"
    assert region_from_address("140405, Московская обл, Коломна г, ул. Ленина") == "Московская область"
    assert region_from_address("143000, Московская область, г. Одинцово") == "Московская область"
    assert region_from_address("190000, г. Санкт-Петербург") is None
