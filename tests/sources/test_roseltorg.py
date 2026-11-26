# ruff: noqa: E501  (expected-value tables copied verbatim from the captures)
"""Росэлторг: ajax search listing (HTML fragment) + SSR lot card, on real captures."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from mprobot.core.models import SourcePage
from mprobot.sources.platforms.roseltorg import DESCRIPTOR, LISTING_URL, RoseltorgSource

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
        assert lot.customer_name == org
        assert lot.customer_inn == inn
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
    assert lot.customer_inn == "7701058410"
    assert lot.procedure_type == "Запрос о предоставлении ценовой информации"
    assert lot.delivery_text == "г.Москва"
    assert lot.kp_deadline == _msk("27.11.2026 14:00")


@pytest.mark.asyncio
async def test_iter_pages_queries_com_place_with_word_and_page():
    seen = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            seen.append(request)
            return httpx.Response(200, content=(FIX / "listing-finished.html").read_bytes())
        router.get(LISTING_URL).mock(side_effect=reply)
        pages = [p async for p in RoseltorgSource(client, words=("лицензии",), max_pages=2).iter_pages({})]
    assert [p.next_cursor for p in pages] == [{"word": 0, "page": 1}, {"word": 0, "page": 2}]
    params = seen[0].url.params
    assert params["place"] == "com" and params["query_field"] == "лицензии" and params["page"] == "1"
    assert seen[0].headers["X-Requested-With"] == "XMLHttpRequest"


def test_descriptor():
    assert DESCRIPTOR.id == "roseltorg" and DESCRIPTOR.transport == "direct"
    assert "www.roseltorg.ru" in DESCRIPTOR.allowlist
