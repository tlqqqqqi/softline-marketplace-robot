"""ЕИС «Запросы цен товаров, работ, услуг»: RSS window, card + docs + org pages, from live captures (2026-11-27)."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.config import Settings
from mprobot.core.models import LotCandidate, SourcePage
from mprobot.sources.base import ParseDriftError, RateLimitError, TransportConfigError
from mprobot.sources.http import build_client
from mprobot.sources.platforms.eis import (
    CARD_URL,
    DESCRIPTOR,
    DOCS_URL,
    ORG_URL,
    PROCEDURE_TYPE,
    RSS_URL,
    TRU_URL,
    CardBudgetExhausted,
    EisSource,
    enrich,
    utc_offset_hours,
)
from mprobot.sources.registry import load_descriptors

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "eis"
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def _src(client=None, **kw) -> EisSource:
    kw.setdefault("queries", ("программное обеспечение",))
    return EisSource(client, wait=wait_none(), now=lambda: NOW, **kw)


def _lots(name="rss-programmnoe.xml") -> dict[str, LotCandidate]:
    parsed = _src().parse(SourcePage(payload=(FIX / name).read_bytes(), page_number=1))
    assert parsed.errors == 0
    return {lot.external_id: lot for lot in parsed}


def _fx(name: str) -> str:
    return (FIX / name).read_text()


# --- RSS listing -----------------------------------------------------------------------------------------------


def test_rss_window_keeps_open_software_price_requests():
    lots = _lots()
    # 36 items in the window; the two whose answer window closed on 02.11.2026 are dropped
    assert len(lots) == 34
    assert "0834600005926000013" not in lots and "0834600005926000012" not in lots
    for lot in lots.values():
        assert lot.platform == "eis"
        assert lot.url == f"https://zakupki.gov.ru/epz/pricereq/card/common-info.html?reestrNumber={lot.external_id}"
        assert lot.procedure_type == PROCEDURE_TYPE == "Запрос цен товаров, работ, услуг"
        assert lot.raw["eis_number"] == lot.external_id and lot.raw["kind"] == "pricereq"
        assert lot.raw["status"] in ("Размещен", "Подача предложений")
        assert lot.kp_deadline is None  # the listing has the date only; the card has the time
        assert lot.nmc is None and lot.currency is None and lot.msp_only is None
        # one row carries an empty «Размещено» and no pubDate: unknown stays None
        assert (lot.published_at is None) is (lot.external_id == "0329300011726000098")


def test_rss_lot_every_field():
    lot = _lots()["0117200001726000015"]
    assert lot.title == "Услуги по передаче неисключительных прав (лицензии) на программное обеспечение. Офисный пакет"
    assert lot.customer_name is None  # not in the feed
    assert lot.published_at == datetime(2026, 11, 26, 21, 0, tzinfo=UTC)  # «Размещено: 27.11.2026» 00:00 MSK
    assert lot.raw["status"] == "Размещен"
    assert lot.raw["labels"]["Дата окончания предоставления ценовой информации"] == "02.12.2026"
    assert lot.raw["pub_date"] == "Fri, 27 Nov 2026 08:42:45 GMT"
    assert lot.evidence["title"].quote.startswith("Наименование объекта закупки: Услуги по передаче")
    assert lot.evidence["kp_deadline_date"].quote == "Дата окончания предоставления ценовой информации: 02.12.2026"


def test_search_parameter_labels_do_not_leak_into_the_result():
    # «Статус: Размещен, Подача предложений» is a search parameter, before «Найденный результат»
    assert _lots()["0297500000126000062"].raw["status"] == "Подача предложений"


def test_non_software_titles_are_skipped():
    payload = (FIX / "rss-kaspersky.xml").read_bytes().replace(
        ("Оказание услуг по продлению неисключительных прав использования "
         "антивирусного программного продукта «Касперский»").encode(), "Поставка щебня".encode())
    assert len(_src().parse(SourcePage(payload=payload, page_number=1))) == 0
    assert len(_lots("rss-kaspersky.xml")) == 1


def test_unknown_status_is_a_row_error_and_closed_ones_are_skipped():
    raw = (FIX / "rss-kaspersky.xml").read_bytes()
    closed = raw.replace("Статус: &lt;/strong&gt;Подача предложений&lt;br".encode(),
                         "Статус: &lt;/strong&gt;Завершен&lt;br".encode())
    assert len(_src().parse(SourcePage(payload=closed, page_number=1))) == 0
    odd = raw.replace("Статус: &lt;/strong&gt;Подача предложений&lt;br".encode(),
                      "Статус: &lt;/strong&gt;Что-то новое&lt;br".encode())
    with pytest.raises(ParseDriftError):  # the only row fails: 1/1 > drift ratio
        _src().parse(SourcePage(payload=odd, page_number=1))


def test_not_rss_is_drift_and_empty_channel_is_zero_lots():
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b"<html><body>blocked</body></html>", page_number=1))
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss/>', page_number=1))
    empty = b'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title></channel></rss>'
    assert _src().parse(SourcePage(payload=empty, page_number=1)) == []


# --- card ------------------------------------------------------------------------------------------------------


def test_card_enrichment_every_field_altai():
    lot = _lots()["0117200001726000015"]
    out = enrich(lot, _fx("card-0117200001726000015.html"), _fx("docs-0117200001726000015.html"),
                 org_html=_fx("org-01172000017.html"))
    assert out.customer_name == "МИНИСТЕРСТВО ЭКОНОМИЧЕСКОГО РАЗВИТИЯ АЛТАЙСКОГО КРАЯ"
    assert out.customer_inn == "2221017310"
    assert out.region == "Алтайский край"
    # «02.12.2026 18:00» local time, Алтайский край = UTC+7
    assert out.kp_deadline == datetime(2026, 12, 2, 11, 0, tzinfo=UTC)
    assert out.evidence["kp_deadline"].quote.endswith("02.12.2026 18:00 (Алтайский край, UTC+7)")
    assert out.evidence["kp_deadline"].source == "card"
    assert out.payment_text.startswith("Оплата производится в безналичном порядке")
    assert out.delivery_text == ("Услуга должна быть оказана в течение 5 (Пяти) календарных дней "
                                 "с момента заключения Контракта")
    assert out.contract_text is None  # «Информация отсутствует»
    assert out.requirements_text == "Размер обеспечения исполнения контракта: 10% от цены Контракта"
    assert out.nmc is None and out.msp_only is None
    (item,) = out.items
    assert item.name == ("Программное обеспечение: R7DTB.UR.OV.3Y3Y0.0725.050X Десктоп Р7-Офис*. "
                         "Профессиональный (Десктопная версия)")
    assert item.qty == Decimal("60") and item.unit == "Штука" and item.okpd2 == "58.29.11.000"
    assert out.raw["card"]["items"][0]["ktru"] == "58.29.11.000-00000004"
    assert out.raw["card"]["items"][0]["chars"]["Вид лицензии"] == "Простая (неисключительная)"
    assert [(d.name, d.url) for d in out.docs] == [(
        "Техническое задание.docx",
        "https://zakupki.gov.ru/44fz/filestore/public/1.0/download/pricereq/file.html?uid=01A21C259B787195940225F672E96ADA",
    )]
    assert out.raw["card"]["org_code"] == "01172000017"
    assert out.raw["card"]["contact"]["email"] == "a.nagornov@econom22.ru"
    assert out.raw["card"]["answer_from"] == "27.11.2026 15:45"
    assert out.raw["eis_number"] == "0117200001726000015"


def test_card_moscow_nine_items_two_docs():
    lot = _lots()["0373100084626001266"]
    out = enrich(lot, _fx("card-0373100084626001266.html"), _fx("docs-0373100084626001266.html"))
    assert out.customer_name.startswith('ФЕДЕРАЛЬНОЕ ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ "НАЦИОНАЛЬНЫЙ МЕДИЦИНСКИЙ')
    assert out.customer_inn is None  # no org page given
    assert out.region == "Москва"
    assert out.kp_deadline == datetime(2026, 11, 27, 12, 0, tzinfo=UTC)  # 15:00 MSK
    assert [i.qty for i in out.items] == [Decimal(q) for q in ("450", "40", "8", "50", "4", "105", "450", "2", "498")]
    assert {i.name for i in out.items} == {"Программное обеспечение"}
    assert [d.name for d in out.docs] == ["Форма (шаблон) КП.doc", "Описание объекта закупки.docx"]


def test_card_stavropol_contract_text_and_units():
    lot = _lots()["0321200022026000992"]
    out = enrich(lot, _fx("card-0321200022026000992.html"), _fx("docs-0321200022026000992.html"))
    assert out.region == "Ставропольский край"
    assert out.kp_deadline == datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
    assert out.contract_text.startswith("Поставка товара осуществляется в срок не позднее 10")
    assert out.delivery_text.startswith("Поставка Товара осуществляется Поставщиком с разгрузкой")
    assert [(i.qty, i.unit) for i in out.items] == [(Decimal(1), "Условная единица")] * 2
    assert [d.name for d in out.docs] == ["Запрос ценовых предложений.docx"]


def test_unknown_region_leaves_deadline_unknown():
    lot = _lots()["0117200001726000015"]
    html = _fx("card-0117200001726000015.html").replace("Алтайский край\n", "Где-то\n")
    out = enrich(lot, html, _fx("docs-0117200001726000015.html"))
    assert out.region == "Где-то" and out.kp_deadline is None
    assert out.raw["card"]["answer_until"] == "02.12.2026 18:00"


def test_card_without_landmarks_is_drift():
    lot = _lots()["0117200001726000015"]
    with pytest.raises(ParseDriftError):
        enrich(lot, "<html><body>Сервис недоступен</body></html>", "")


def test_foreign_document_links_are_dropped():
    lot = _lots()["0117200001726000015"]
    docs = _fx("docs-0117200001726000015.html").replace(
        "https://zakupki.gov.ru/44fz/filestore", "https://evil.example.com/44fz/filestore")
    out = enrich(lot, _fx("card-0117200001726000015.html"), docs)
    assert out.docs == () and out.raw["dropped_docs"][0]["url"].startswith("https://evil.example.com/")


@pytest.mark.parametrize(("region", "hours"), [
    ("Москва", 3), ("Калининградская обл", 2), ("Самарская область", 4), ("Свердловская обл.", 5),
    ("Омская область", 6), ("Республика Алтай", 7), ("Иркутская область", 8), ("Забайкальский край", 9),
    ("Приморский край", 10), ("Сахалинская область", 11), ("Камчатский край", 12),
    ("Ханты-Мансийский автономный округ - Югра", 5), ("г. Санкт-Петербург", 3), ("Чувашская Республика - Чувашия", 3),
    ("Республика Саха (Якутия)", None), ("", None),
])
def test_region_utc_offsets(region, hours):
    assert utc_offset_hours(region) == hours


# --- I/O: pages, card fetch, budget ---------------------------------------------------------------------------


@respx.mock
async def test_iter_pages_one_window_per_query_and_cursor_wraps():
    seen = []

    def rss(request):
        q = dict(request.url.params)
        seen.append(q["searchString"])
        assert q["published"] == q["proposed"] == "on" and "ended" not in q and "cancelled" not in q
        return httpx.Response(200, content=(FIX / "rss-kaspersky.xml").read_bytes())

    respx.get(RSS_URL).mock(side_effect=rss)
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензии", "Касперский", "антивирус")).iter_pages({"i": 1})]
    assert seen == ["Касперский", "антивирус"]
    assert [p.next_cursor for p in pages] == [{"i": 2}, {"i": 0}]


@respx.mock
async def test_fetch_card_reads_card_docs_org_once_per_org():
    lot = _lots()["0117200001726000015"]
    n = lot.external_id
    card = respx.get(CARD_URL.format(n=n)).mock(return_value=httpx.Response(200, text=_fx(f"card-{n}.html")))
    docs = respx.get(DOCS_URL.format(n=n)).mock(return_value=httpx.Response(200, text=_fx(f"docs-{n}.html")))
    org = respx.get(ORG_URL.format(code="01172000017")).mock(
        return_value=httpx.Response(200, text=_fx("org-01172000017.html")))
    async with httpx.AsyncClient() as client:
        src = _src(client)
        out = await src.fetch_card(lot)
        again = await src.fetch_card(lot)
    assert out.customer_inn == again.customer_inn == "2221017310"
    assert card.call_count == docs.call_count == 2 and org.call_count == 1
    assert len(out.items) == 1 and len(out.docs) == 1


@respx.mock
async def test_fetch_card_pulls_the_full_item_table_when_the_card_shows_a_full_page():
    lot = _lots()["0373100084626001266"]
    n = lot.external_id
    respx.get(CARD_URL.format(n=n)).mock(return_value=httpx.Response(200, text=_fx(f"card-{n}.html")))
    respx.get(DOCS_URL.format(n=n)).mock(return_value=httpx.Response(200, text=_fx(f"docs-{n}.html")))
    respx.get(ORG_URL.format(code="03731000846")).mock(return_value=httpx.Response(404))
    tru = respx.get(TRU_URL).mock(return_value=httpx.Response(200, text=_fx(f"tru-{n}-p5.html")))
    async with httpx.AsyncClient() as client:
        out = await _src(client, items_page_size=9).fetch_card(lot)  # the card shows 9 rows = a full page of 9
    assert tru.call_count == 1
    assert dict(tru.calls[0].request.url.params) == {"reestrNumber": n, "page": "1", "pageSize": "500"}
    assert len(out.items) == 5  # the fragment wins (the captured fragment holds 5 rows)
    assert out.customer_inn is None and "org_error" in out.raw["card"]  # a failed org page never fails the card


@respx.mock
async def test_card_budget_per_run():
    lot = _lots()["0117200001726000015"]
    n = lot.external_id
    card = respx.get(CARD_URL.format(n=n)).mock(return_value=httpx.Response(200, text=_fx(f"card-{n}.html")))
    respx.get(DOCS_URL.format(n=n)).mock(return_value=httpx.Response(200, text=_fx(f"docs-{n}.html")))
    respx.get(ORG_URL.format(code="01172000017")).mock(
        return_value=httpx.Response(200, text=_fx("org-01172000017.html")))
    async with httpx.AsyncClient() as client:
        src = _src(client, card_budget=1)
        await src.fetch_card(lot)
        with pytest.raises(CardBudgetExhausted):
            await src.fetch_card(lot)
    assert card.call_count == 1


def test_descriptor_is_gov_and_fails_closed_without_proxy():
    assert load_descriptors()["eis"] is DESCRIPTOR
    assert DESCRIPTOR.transport == "gov" and DESCRIPTOR.allowlist == frozenset({"zakupki.gov.ru"})
    with pytest.raises(TransportConfigError):
        build_client(Settings(_env_file=None, gov_proxy_url=""), DESCRIPTOR)
    src = DESCRIPTOR.factory(Settings(_env_file=None), None)
    assert isinstance(src, EisSource) and src.supports_card and src.card_budget > 0


@respx.mock
async def test_windows_per_run_cap_resumes_from_cursor():
    respx.get(RSS_URL).mock(return_value=httpx.Response(200, content=(FIX / "rss-kaspersky.xml").read_bytes()))
    async with httpx.AsyncClient() as client:
        src = _src(client, queries=("лицензии", "Касперский", "антивирус", "подписка"), windows_per_run=2)
        first = [p.next_cursor async for p in src.iter_pages({})]
        second = [p.next_cursor async for p in src.iter_pages(first[-1])]
    assert first == [{"i": 1}, {"i": 2}] and second == [{"i": 3}, {"i": 0}]


@respx.mock
async def test_eis_block_page_403_is_a_rate_limit():
    # ЕИС answers 403 «подозрительная активность» to a burst: back off, the run stops politely
    respx.get(RSS_URL).mock(return_value=httpx.Response(403, text="ЕИС: подозрительная активность"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(RateLimitError):
            [p async for p in _src(client).iter_pages({})]
