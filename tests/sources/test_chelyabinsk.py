# ruff: noqa: E501  (expected-value tables copied verbatim from the captures)
"""Челябинск: vendorportal.ru offer invitations, listing (HTML table) + public card, real captures."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from mprobot.core.models import LotCandidate, SourcePage
from mprobot.sources.http import RateLimiter
from mprobot.sources.platforms.chelyabinsk import DESCRIPTOR, SEARCH_URL, ChelyabinskSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "chelyabinsk"
YEKT = ZoneInfo("Asia/Yekaterinburg")


def _t(s: str) -> datetime:
    return datetime.strptime(s, "%d.%m.%Y %H:%M").replace(tzinfo=YEKT)


# (number, type, title, customer, inn, published, deadline, nmc), from the raw HTML
EXPECTED = [
    ("110690", "Запрос коммерческих предложений", "Поставка светодиодного светильника", 'МБУДО "ДШИ №12" Г. ЧЕЛЯБИНСКА', "7448028393", "26.11.2026 18:14", "04.12.2026 16:12", None),
    ("110689", "Закупка на основании пункта 4 части 1 статьи 93 44-ФЗ", "Поставка бумаги офисной Илим Стандарт А4", 'МБУДО "ДШИ №6" ГОРОДА ЧЕЛЯБИНСКА', "7449031617", "26.11.2026 17:32", "02.12.2026 17:00", None),
    ("110688", "Закупка на основании пункта 5 части 1 статьи 93 44-ФЗ", "Покупка овощей и фруктов на декабрь 2026 урожая 2026г", 'МБДОУ "ДС № 367 Г. ЧЕЛЯБИНСКА"', "7452022161", "26.11.2026 17:36", "27.11.2026 11:29", None),
    ("110687", "Закупка на основании пункта 4 части 1 статьи 93 44-ФЗ", "Поставка, установка и настройка ПО VipNet Client", "МБУ ДО СШОР № 1 ПО КОНЬКОБЕЖНОМУ СПОРТУ Г. ЧЕЛЯБИНСКА", "7453025447", "26.11.2026 17:35", "30.11.2026 08:30", None),
    ("110686", "Закупка малого объема на основании 223-ФЗ", "Выполнение работ по комплексному техническому обследованию недвижимого имущества", 'МАУ "ЦПКиО им. Ю.А. Гагарина"', "7453044760", "26.11.2026 16:20", "30.11.2026 12:00", "84000.00"),
    ("110685", "Запрос коммерческих предложений", "Физическая охрана для МБДОУ ДС № 479 г.Челябинска на 2027г.", 'МБДОУ "ДС № 479 Г. ЧЕЛЯБИНСКА"', "7448026117", "26.11.2026 16:17", "27.11.2026 12:00", None),
    ("110684", "Запрос коммерческих предложений", "Евроцилиндр для замка с вертушкой 30х30 длина 60 мм", 'МАОУ "СОШ № 36 Г. ЧЕЛЯБИНСКА"', "7447032781", "26.11.2026 15:43", "01.12.2026 08:00", None),
    ("110683", "Запрос коммерческих предложений", "Бумага офисная Снегурочка А4, 80г/м2, 500л., 146%", 'МАОУ "СОШ № 36 Г. ЧЕЛЯБИНСКА"', "7447032781", "26.11.2026 15:36", "01.12.2026 08:00", None),
    ("110682", "Запрос коммерческих предложений", "Интерактивная панель 75' Российская Федерация с дополнительным OPS блоком", 'МАОУ "СОШ № 36 Г. ЧЕЛЯБИНСКА"', "7447032781", "26.11.2026 15:11", "01.12.2026 08:00", None),
    ("110681", "Закупка малого объема на основании 223-ФЗ", "Поставка тележки покупательской металлической", 'МАОУ "МЛ № 148 Г. ЧЕЛЯБИНСКА"', "7453035639", "26.11.2026 15:19", "30.11.2026 09:00", None),
]


def test_listing_ten_lots_every_field():
    page = SourcePage(payload=(FIX / "listing-open.html").read_bytes(), page_number=1)
    lots = ChelyabinskSource(None).parse(page)
    assert len(lots) == 20 and lots.errors == 0
    for lot, (num, ptype, title, cust, inn, pub, deadline, nmc) in zip(lots, EXPECTED, strict=False):
        assert lot.platform == "chelyabinsk" and lot.external_id == num
        assert lot.url == f"https://vendorportal.ru/Market/OfferInvitationOpen/View/{num}?isReadOnly=True"
        assert lot.title == title and lot.procedure_type == ptype
        assert lot.customer_name == cust and lot.customer_inn == inn
        assert lot.region == "Челябинская область"
        assert lot.published_at == _t(pub) and lot.kp_deadline == _t(deadline)
        assert lot.nmc == (Decimal(nmc) if nmc else None)
        assert lot.currency == ("RUB" if nmc else None) and lot.nmc_with_vat is None
        assert lot.msp_only is None and lot.items == () and lot.docs == ()
        assert lot.payment_text is None and lot.contract_text is None and lot.requirements_text is None
        assert lot.delivery_text is None and lot.kp_validity_text is None
        assert lot.raw["has_offers"] in ("Да", "Нет")


async def _card(num: str) -> LotCandidate:
    lot = LotCandidate(platform="chelyabinsk", external_id=num, title="t",
                       url=f"https://vendorportal.ru/Market/OfferInvitationOpen/View/{num}?isReadOnly=True")
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        router.get(f"https://vendorportal.ru/Market/OfferInvitationOpen/View/{num}").mock(
            return_value=httpx.Response(200, content=(FIX / f"card-{num}.html").read_bytes()))
        return await ChelyabinskSource(client).fetch_card(lot)


@pytest.mark.asyncio
async def test_card_vipnet_items_payment_delivery_docs():
    lot = await _card("110687")
    assert [(i.name, i.qty, i.unit) for i in lot.items] == [
        ("Компакт-диск с дистрибутивом — ViPNet Client 4 версия 4.5 не ниже сборки 4.5.3.65160;", Decimal("1.000"), "Штука"),
        ("Установка и настройка ПО VipNet Client", Decimal("1.000"), "Штука"),
    ]
    assert all(i.unit_price is None for i in lot.items)
    assert lot.customer_name.startswith("МУНИЦИПАЛЬНОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ ДОПОЛНИТЕЛЬНОГО ОБРАЗОВАНИЯ")
    assert lot.payment_text == "в течение 7 рабочих дней с момента подписания документов о приемке заказчиком"
    assert lot.evidence["payment_text"].source == "card"
    assert lot.delivery_text == "до 10 декабря 2026 года; г. Челябинска, ул. Худякова, 24А"
    assert lot.kp_deadline == _t("30.11.2026 08:30")
    assert lot.procedure_type == "Закупка на основании пункта 4 части 1 статьи 93 44-ФЗ"
    assert lot.nmc is None and lot.currency == "RUB"
    assert [(d.name, d.url) for d in lot.docs] == [
        ("проект контракта ППЮУ.docx", "https://vendorportal.ru/Files/Download/cc98e182-6c81-448d-b48d-1338adbe2b6f")]


@pytest.mark.asyncio
async def test_card_item_name_equal_to_description_is_not_doubled():
    lot = await _card("110485")
    assert len(lot.items) == 1 and lot.items[0].unit == "Условная единица"
    assert "—" not in lot.items[0].name
    assert lot.payment_text.startswith("Оплата по контракту производится Заказчиком в течение 10")
    assert [d.name for d in lot.docs] == ["11 запрос электронные системы 2027.pdf", "запрос электронные системы.doc"]


@pytest.mark.asyncio
async def test_iter_pages_posts_open_status_and_stops_on_short_page():
    seen = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            seen.append(request)
            return httpx.Response(200, content=(FIX / "listing-open.html").read_bytes())
        router.post(SEARCH_URL).mock(side_effect=reply)
        pages = [p async for p in ChelyabinskSource(client).iter_pages({})]
    assert len(pages) == 1  # 20 rows < page size 100
    form = dict(x.split("=", 1) for x in seen[0].content.decode().split("&"))
    assert form["Filter.Status"] == "4" and form["Filter.pageSize"] == "100"
    assert seen[0].headers["X-Requested-With"] == "XMLHttpRequest"


def _short_listing(rows: int) -> bytes:
    """The real capture cut down to its header row and first `rows` data rows."""
    html = (FIX / "listing-open.html").read_text()
    head, sep, rest = html.partition('<table class="tableList"')
    table, _, tail = rest.partition("</table>")
    trs = table.split("<tr")
    return (head + sep + "<tr".join(trs[:rows + 2]) + "</table>" + tail).encode()


async def _scan(cursor: dict, full_pages: set[int], **kwargs):
    seen: list[int] = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            page = int(request.url.params["page"])
            seen.append(page)
            body = (FIX / "listing-open.html").read_bytes() if page in full_pages else _short_listing(5)
            return httpx.Response(200, content=body)
        router.post(SEARCH_URL).mock(side_effect=reply)
        source = ChelyabinskSource(client, limiter=RateLimiter(1000), page_size=20, **kwargs)
        pages = [p async for p in source.iter_pages(cursor)]
    return seen, pages


@pytest.mark.asyncio
async def test_iter_pages_follows_full_pages_and_resets_after_the_last():
    seen, pages = await _scan({}, {1, 2})
    assert seen == [1, 2, 3]
    assert [p.next_cursor for p in pages] == [{"page": 2}, {"page": 3}, {"page": 1}]
    assert len(ChelyabinskSource(None).parse(pages[2])) == 5


@pytest.mark.asyncio
async def test_iter_pages_page_budget_ends_the_run_and_the_cursor_resumes():
    seen, pages = await _scan({}, set(range(1, 20)), max_pages=3)
    assert seen == [1, 2, 3] and pages[-1].next_cursor == {"page": 4}
    seen, pages = await _scan(pages[-1].next_cursor, {4}, max_pages=3)
    assert seen == [4, 5] and pages[-1].next_cursor == {"page": 1}
    seen, _ = await _scan({"page": "junk"}, set())
    assert seen == [1]


def test_descriptor():
    assert DESCRIPTOR.transport == "ru" and DESCRIPTOR.allowlist == frozenset({"vendorportal.ru"})
