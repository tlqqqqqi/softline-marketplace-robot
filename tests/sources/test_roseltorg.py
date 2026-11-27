# ruff: noqa: E501  (expected-value tables copied verbatim from the captures)
"""Росэлторг: ajax search listing (HTML fragment) + SSR lot card, on real captures."""

import dataclasses
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from mprobot.core.models import SourcePage
from mprobot.sources.http import RateLimiter
from mprobot.sources.platforms.roseltorg import DESCRIPTOR, LISTING_URL, RoseltorgSource, msp_restriction

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "roseltorg"
MSK = ZoneInfo("Europe/Moscow")


def _page(name: str) -> SourcePage:
    return SourcePage(payload=(FIX / name).read_bytes(), page_number=1)


def _msk(s: str) -> datetime:
    return datetime.strptime(s, "%d.%m.%Y %H:%M").replace(tzinfo=MSK)


# (number/lot, title, region, organizer, inn, nmc, type, deadline MSK), from the raw HTML
EXPECTED = [
    ("COM26112600091/1", "Оказание услуг по предоставлению неисключительных прав (лицензий) на использование программного обеспечения, предназначенного для электронного декларирования и его сопровождение", "г. Москва", "НЕКОММЕРЧЕСКАЯ ОРГАНИЗАЦИЯ ФОНД РАЗВИТИЯ ЦЕНТРА РАЗРАБОТКИ И КОММЕРЦИАЛИЗАЦИИ НОВЫХ ТЕХНОЛОГИЙ", "7701058410", None, "Запрос о предоставлении ценовой информации", "27.11.2026 14:00"),
    ("B2411261805584/1", "Поставка программного обеспечения и простых (неисключительных) лицензий на право использования программ для ЭВМ для нужд АНО «Больше, чем путешествие»", "г. Москва", 'Автономная Некоммерческая организация "Центр Экономического Мониторинга, Анализа и Консалтинга"', "9709089125", "7069131.34", "Процедура по закупке с выбором победителя", "02.12.2026 09:00"),
    ("COM05112600033/1", "Выполнение работ по инженерной подготовке (отсыпке) площадки под поисковую скважину на одном из лицензионных участков Заказчика (Ладукетский ЛУ, Северо-Варейский 3 ЛУ, Южно-Паютский ЛУ)", "Ямало-Ненецкий АО", "Общество с ограниченной ответственностью «Варейнефтегаз»", "8904094487", None, "Запрос предложений", "04.12.2026 12:00"),
    ("COM19112600043/1", "Адаптация и сопровождение экземпляров Систем КонсультантПлюс на основе специального лицензионного программного обеспечения, обеспечивающего совместимость услуг с установленными в ООО «Москва Карго» экземплярами Систем КонсультантПлюс", "Московская область", 'Общество с ограниченной ответственностью "Москва Карго"', "5047109796", "1234585.08", "Запрос предложений", "01.12.2026 11:00"),
    ("B2511261153331/1", "Предоставление права на использование программного обеспечения «ContentReader PDF 15 Business» на условиях простой (неисключительной) конкурентной лицензии на 25 шт.", "г. Москва", 'Автономная Некоммерческая организация "Центр Экономического Мониторинга, Анализа и Консалтинга"', "9709089125", None, "Процедура по закупке без выбора победителя", "03.12.2026 11:00"),
    ("B2411261047067/1", "Услуга на предоставление права использования программного обеспечения для проведения осмотров приборов учета электрической энергии на условиях простой (неисключительной) лицензии", "Новосибирская область", 'АКЦИОНЕРНОЕ ОБЩЕСТВО "НОВОСИБИРСКЭНЕРГОСБЫТ"', "5407025576", "499999.00", "Процедура по закупке с выбором победителя", "27.11.2026 17:00"),
    ("B2611262127395/1", "Оказание услуг по сопровождению деятельности администратора КЦР с выдачей сертификата администратора КЦР и получение лицензии на право использования СКЗИ КриптоПро CSP", "г. Москва", 'АКЦИОНЕРНОЕ ОБЩЕСТВО "КОНЦЕРН "МОРИНФОРМСИСТЕМА - АГАТ"', "7720544208", None, "Процедура по закупке с выбором победителя", "02.12.2026 18:00"),
    ("B2108261152279/1", "г.Ноябрьск -Новопортовское м/р", "г. Санкт-Петербург", 'ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ПОСЛЕДНЯЯ МИЛЯ"', "7801725308", None, "Процедура по закупке без выбора победителя", "29.12.2026 13:53"),
    ("B2411261130214/1", "Предоставление на условиях простой (неисключительной) лицензии прав пользования программным обеспечением и поставка сертификатов технической поддержки программного обеспечения для нужд Российского общества «Знание».", "г. Москва", 'ОБЩЕРОССИЙСКАЯ ОБЩЕСТВЕННО-ГОСУДАРСТВЕННАЯ ПРОСВЕТИТЕЛЬСКАЯ ОРГАНИЗАЦИЯ "РОССИЙСКОЕ ОБЩЕСТВО "ЗНАНИЕ"', "7706439561", None, "Процедура по закупке без выбора победителя", "01.12.2026 12:00"),
    ("B2611261606135/1", "Поставка простых (неисключительных) лицензий на право использования антивирусного программного обеспечения «Kaspersky Endpoint Detection and Response для бизнеса Оптимальный» для нужд АНО «Больше, чем путешествие»", "г. Москва", 'Автономная Некоммерческая организация "Центр Экономического Мониторинга, Анализа и Консалтинга"', "9709089125", "3143.00", "Процедура по закупке с выбором победителя", "04.12.2026 08:00"),
]


def test_listing_ten_active_lots_every_field():
    lots = RoseltorgSource(None).parse(_page("listing-active.html"))
    assert lots.errors == 0 and len(lots) == 10
    for lot, (ext, title, region, org, inn, nmc, ptype, deadline) in zip(lots, EXPECTED, strict=True):
        assert lot.platform == "roseltorg"
        assert lot.external_id == ext
        assert lot.url == f"https://www.roseltorg.ru/procedure/{ext}"
        assert lot.title == title
        assert lot.region == region
        assert lot.customer_name is None and lot.customer_inn is None  # the listing names the organiser only
        assert lot.raw["organizer_name"] == org
        assert lot.raw["organizer_inn"] == inn
        assert lot.nmc == (Decimal(nmc) if nmc else None)
        assert lot.currency == ("RUB" if nmc else None)
        assert lot.nmc_with_vat is None
        assert lot.procedure_type == ptype
        assert lot.kp_deadline == _msk(deadline)
        assert lot.published_at is None and lot.msp_only is None
        assert lot.items == () and lot.docs == ()
        assert lot.payment_text is None and lot.contract_text is None and lot.requirements_text is None
        assert lot.delivery_text is None and lot.kp_validity_text is None
        assert lot.raw["status"].startswith("Прием заявок")
        assert lot.evidence["kp_deadline"].quote.startswith("Окончание приема заявок")


def test_finished_procedures_are_skipped_not_errors():
    lots = RoseltorgSource(None).parse(_page("listing-finished.html"))
    assert len(lots) == 0 and lots.errors == 0


async def _card(number: str, listing_lot):
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        router.get(f"https://www.roseltorg.ru/procedure/{number}/1").mock(
            return_value=httpx.Response(200, content=(FIX / f"card-{number}.html").read_bytes()))
        return await RoseltorgSource(client).fetch_card(listing_lot)


def _from_listing(ext: str):
    lots = RoseltorgSource(None).parse(_page("listing-active.html"))
    return next(lot for lot in lots if lot.external_id == ext)


@pytest.mark.asyncio
async def test_card_kaspersky_items_price_vat_payment_customer_docs():
    lot = await _card("B2611261606135", _from_listing("B2611261606135/1"))
    assert len(lot.items) == 1
    item = lot.items[0]
    assert item.name.startswith("Поставка простых (неисключительных) лицензий")
    assert "KL4708RATFR" in item.name
    assert item.okpd2 == "62.01" and item.qty == Decimal("1.000") and item.unit == "штука"
    assert item.unit_price == Decimal("3143.00")
    assert lot.nmc == Decimal("3143.00") and lot.nmc_with_vat is True and lot.currency == "RUB"
    assert lot.customer_name == 'АНО "БОЛЬШЕ, ЧЕМ ПУТЕШЕСТВИЕ", АНО "БЧП"'
    assert lot.customer_inn == "9704178727"
    assert lot.payment_text == "Согласно условий Проекта договора"
    assert lot.evidence["payment_text"].source == "card"
    assert lot.delivery_text == "Услуга оказывается удаленно."
    assert lot.published_at == _msk("26.11.2026 16:06")
    assert lot.procedure_type == "Процедура по закупке с выбором победителя"
    assert lot.msp_only is None
    names = [d.name for d in lot.docs]
    assert names[:3] == ["626_Форма_Заявки_ЗЦ.docx", "проект_поставка лицензий антивируса Касперский.docx",
                         "626_Документация_ЗЦ.pdf"]
    assert lot.docs[0].url == "https://business.roseltorg.ru/api/v1/documents/3ca80c12-f5e4-455b-ae48-e659d4634ef1"


@pytest.mark.asyncio
async def test_card_unnamed_item_without_price_uses_okpd_name():
    lot = await _card("COM26112600091", _from_listing("COM26112600091/1"))
    assert len(lot.items) == 1
    item = lot.items[0]
    assert item.name == "Услуги по изданию прочего программного обеспечения"
    assert item.okpd2 == "58.29" and item.qty == Decimal("1.000") and item.unit == "УСЛ ЕД"
    assert item.unit_price is None
    assert lot.customer_name == "НЕКОММЕРЧЕСКАЯ ОРГАНИЗАЦИЯ ФОНД РАЗВИТИЯ ЦЕНТРА РАЗРАБОТКИ И КОММЕРЦИАЛИЗАЦИИ НОВЫХ ТЕХНОЛОГИЙ"
    assert lot.customer_inn == "7701058410"
    assert lot.procedure_type == "Запрос о предоставлении ценовой информации"
    assert lot.delivery_text == "г.Москва"
    assert lot.kp_deadline == _msk("27.11.2026 14:00")
    # the card shows a 0,00 placeholder price with a «с НДС» label: no NMC disclosed, so VAT is unknown
    assert lot.nmc is None and lot.nmc_with_vat is None and lot.currency is None
    assert "nmc" not in lot.evidence
    # document links on com.roseltorg.ru are the platform's own host
    assert [d.url.split("/name/")[0] for d in lot.docs] == [
        "https://com.roseltorg.ru/file/get/t/LotDocuments/id/4616886",
        "https://com.roseltorg.ru/file/get/t/LotDocuments/id/4616887",
    ]


def _card_html(number: str) -> str:
    return (FIX / f"card-{number}.html").read_text()


def _lot(ext: str = "B2611261606135/1", **changes):
    return dataclasses.replace(_from_listing(ext), **changes)


def test_card_customer_name_and_inn_come_from_one_entity():
    html = _card_html("B2611261606135")
    lot = RoseltorgSource(None).parse_card(_lot(), html)
    assert (lot.customer_name, lot.customer_inn) == ('АНО "БОЛЬШЕ, ЧЕМ ПУТЕШЕСТВИЕ", АНО "БЧП"', "9704178727")
    assert lot.raw["organizer_inn"] == "9709089125"  # the listing's organiser stays in raw only
    no_inn = re.sub(r'<div class="customer-inn">.*?</div>', "", html, count=1, flags=re.S)
    lot = RoseltorgSource(None).parse_card(_lot(), no_inn)
    assert lot.customer_name == 'АНО "БОЛЬШЕ, ЧЕМ ПУТЕШЕСТВИЕ", АНО "БЧП"'
    assert lot.customer_inn is None  # never the organiser's INN under the customer's name
    no_customer = html.replace('class="customer-item"', 'class="x-item"')
    lot = RoseltorgSource(None).parse_card(_lot(), no_customer)
    assert lot.customer_name is None and lot.customer_inn is None


@pytest.mark.parametrize(("text", "expected"), [
    ("Участниками закупки могут быть только субъекты МСП", True),
    ("участниками могут быть только субъекты малого и среднего предпринимательства", True),
    ("Закупка проводится только среди субъектов МСП", True),
    ("закупка только среди МСП", True),
    ("Закупка проводится исключительно среди субъектов малого и среднего предпринимательства", True),
    ("Закупка не только среди субъектов МСП", None),
    ("Участниками могут быть не только субъекты МСП", None),
    ("Закупка не является закупкой среди субъектов МСП", None),
    ("Оплата в течение 7 рабочих дней (для субъектов МСП)", None),
    ("Регистрация для субъектов МСП", None),
    ("", None),
])
def test_msp_only_needs_an_explicit_participation_restriction(text, expected):
    assert msp_restriction(text) is expected


def _with_info(html: str, title: str, value: str) -> str:
    block = (f'<div class="lot-card-info"><div class="lot-card-info__title">{title}</div>'
             f'<div class="lot-card-info__value">{value}</div></div>')
    return html.replace('<div class="lot-card-info lot-type-name">', block + '<div class="lot-card-info lot-type-name">', 1)


def test_card_msp_flag_from_card_info():
    html = _card_html("B2611261606135")
    restricted = _with_info(html, "Участники", "Участниками закупки могут быть только субъекты МСП")
    assert RoseltorgSource(None).parse_card(_lot(), restricted).msp_only is True
    payment = _with_info(html, "Условия оплаты", "Оплата в течение 7 рабочих дней для субъектов МСП")
    assert RoseltorgSource(None).parse_card(_lot(), payment).msp_only is None
    denial = _with_info(html, "Участники", "Закупка не является закупкой только среди субъектов МСП")
    assert RoseltorgSource(None).parse_card(_lot(), denial).msp_only is None


def test_card_doc_links_resolved_and_restricted_to_platform_hosts():
    html = _card_html("B2611261606135")
    extra = "".join(f'<a class="lot-docs__file" title="{name}" href="{href}">{name}</a>' for name, href in [
        ("rel.pdf", "/api/v1/documents/rel"),
        ("plain.pdf", "http://business.roseltorg.ru/api/v1/documents/plain"),
        ("evil.pdf", "https://evil.example/x.pdf"),
        ("sub.pdf", "https://business.roseltorg.ru.evil.example/x.pdf"),
        ("js.pdf", "javascript:alert(1)"),
    ])
    html = html.replace("</body>", extra + "</body>", 1)
    lot = RoseltorgSource(None).parse_card(_lot(), html)
    urls = [d.url for d in lot.docs]
    assert "https://www.roseltorg.ru/api/v1/documents/rel" in urls
    assert all(u.startswith(("https://www.roseltorg.ru/", "https://business.roseltorg.ru/")) for u in urls)
    assert not any(name in [d.name for d in lot.docs] for name in ("plain.pdf", "evil.pdf", "sub.pdf", "js.pdf"))
    assert len(urls) == 5  # the four real documents + the resolved relative one


def test_card_deadline_and_its_quote_move_together():
    stale = _lot(kp_deadline=_msk("01.12.2026 10:00"),
                 evidence={"kp_deadline": "Окончание приема заявок 01.12.2026 10:00"})
    lot = RoseltorgSource(None).parse_card(stale, _card_html("B2611261606135"))
    assert lot.kp_deadline == _msk("04.12.2026 08:00")
    assert lot.evidence["kp_deadline"].source == "card"
    assert "04.12.26 08:00" in lot.evidence["kp_deadline"].quote
    no_steps = _card_html("B2611261606135").replace("lot-steps__heading", "x-heading")
    lot = RoseltorgSource(None).parse_card(stale, no_steps)
    assert lot.kp_deadline == _msk("01.12.2026 10:00")
    assert lot.evidence["kp_deadline"].quote == "Окончание приема заявок 01.12.2026 10:00"


def _full_page() -> bytes:
    return (FIX / "listing-active.html").read_bytes()  # 10 rows = a full page


def _short_page() -> bytes:
    """The real active capture cut down to its first three rows: fewer than 10 = the last page."""
    html = _full_page().decode()
    marker = '<div class="search-results__item '
    head, *rows = html.split(marker)
    return (head + "".join(marker + r for r in rows[:3])).encode()


@pytest.mark.asyncio
async def test_iter_pages_queries_com_place_with_word_and_page():
    seen = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            seen.append(request)
            return httpx.Response(200, content=_short_page())
        router.get(LISTING_URL).mock(side_effect=reply)
        pages = [p async for p in RoseltorgSource(client, words=("лицензии",)).iter_pages({})]
    params = seen[0].url.params
    assert params["place"] == "com" and params["query_field"] == "лицензии" and params["page"] == "1"
    assert seen[0].headers["X-Requested-With"] == "XMLHttpRequest"
    assert [p.next_cursor for p in pages][-1] == {"i": 0, "page": 1}  # completed scan: start over


async def _run(source_kwargs: dict, cursor: dict, full_pages: dict[tuple[str, int], bool]):
    seen: list[tuple[str, int]] = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            key = (request.url.params["query_field"], int(request.url.params["page"]))
            seen.append(key)
            body = _full_page() if full_pages.get(key) else _short_page()
            return httpx.Response(200, content=body)
        router.get(LISTING_URL).mock(side_effect=reply)
        source = RoseltorgSource(client, limiter=RateLimiter(1000), **source_kwargs)
        pages = [p async for p in source.iter_pages(cursor)]
    return seen, [p.next_cursor for p in pages]


@pytest.mark.asyncio
async def test_iter_pages_follows_full_pages_within_the_depth_budget():
    seen, cursors = await _run({"words": ("a", "b"), "max_pages": 3}, {},
                               {("a", 1): True, ("a", 2): True, ("a", 3): True, ("b", 1): True})
    assert seen == [("a", 1), ("a", 2), ("a", 3), ("b", 1), ("b", 2)]
    assert cursors == [{"i": 0, "page": 2}, {"i": 0, "page": 3}, {"i": 1, "page": 1},
                       {"i": 1, "page": 2}, {"i": 0, "page": 1}]


@pytest.mark.asyncio
async def test_iter_pages_resumes_from_the_cursor():
    seen, cursors = await _run({"words": ("a", "b", "c")}, {"i": 1, "page": 2}, {})
    assert seen == [("b", 2), ("c", 1)]
    assert cursors == [{"i": 2, "page": 1}, {"i": 0, "page": 1}]


@pytest.mark.asyncio
async def test_iter_pages_out_of_range_cursor_starts_over():
    seen, _ = await _run({"words": ("a", "b")}, {"i": 7, "page": 3}, {})
    assert seen == [("a", 1), ("b", 1)]


def test_descriptor():
    assert DESCRIPTOR.id == "roseltorg" and DESCRIPTOR.transport == "direct"
    assert DESCRIPTOR.allowlist == frozenset({"www.roseltorg.ru", "business.roseltorg.ru", "com.roseltorg.ru"})


@pytest.mark.parametrize(("text", "expected"), [
    ("Аванс предоставляется только среди субъектов МСП", None),
    ("Только среди субъектов МСП", None),
    ("Заявки принимаются только среди субъектов МСП", True),
])
def test_bare_msp_wording_needs_a_participation_noun(text, expected):
    assert msp_restriction(text) is expected


def test_card_payment_field_never_sets_the_msp_flag():
    html = _with_info(_card_html("B2611261606135"), "Условия оплаты",
                      "Аванс участникам закупки только среди субъектов МСП")
    assert RoseltorgSource(None).parse_card(_lot(), html).msp_only is None


def test_card_with_a_malformed_doc_link_keeps_the_others():
    from mprobot.sources.platforms.roseltorg import doc_url
    assert doc_url("https://[", "https://www.roseltorg.ru/procedure/x") is None
    html = _card_html("B2611261606135")
    good = len(RoseltorgSource(None).parse_card(_lot(), html).docs)
    bad = html.replace("</body>", '<a class="lot-docs__file" title="bad.pdf" href="https://[">bad</a></body>', 1)
    lot = RoseltorgSource(None).parse_card(_lot(), bad)
    assert len(lot.docs) == good and "bad.pdf" not in [d.name for d in lot.docs]
