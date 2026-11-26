# ruff: noqa: E501  (expected-value tables copied verbatim from the captures)
"""Bidzaar: native procedures listing (JSON) + card main-view/positions, on real captures."""

import dataclasses
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import respx

from mprobot.core.models import LotCandidate, SourcePage
from mprobot.sources.http import RateLimiter
from mprobot.sources.platforms.bidzaar import DESCRIPTOR, LISTING_URL, BidzaarSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "bidzaar"
API = "https://bidzaar.com/api/process/light/procedures/read"


def _page() -> SourcePage:
    return SourcePage(payload=(FIX / "listing.json").read_bytes(), page_number=1)


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


# (id, number, title, customer, region, published, deadline), copied from the raw listing JSON
EXPECTED = [
    ("01a21836-db06-7171-8e76-c506a4d641b0", "402-352", "RFI Поставка программного обеспечения для построения Корпоративного Контакт-центра на базе телефонной платформы ПАК «РТУ»", "ГРУППА КОМПАНИЙ МЕДСИ", "г Москва", "2026-11-26T14:31:26.607202Z", "2026-12-10T12:00:00Z"),
    ("01a1c9d1-a7cf-7a47-962d-495d70e233cb", "395-631", "Закупка лицензий Ycrash (Heap Hero)", "НЭКСАЙН", "г Санкт-Петербург", "2026-11-26T14:23:50.373793Z", "2026-12-01T08:00:00Z"),
    ("01a2176b-fe0d-718a-a113-5678931f73aa", "402-163", "Внедрение модулей бюджетирования, казначейства, закупок и учёта запасов (СИЗ) в 1С:ERP", "ЕДИНЫЙ ОПЕРАТОР ИСПЫТАНИЙ", None, "2026-11-26T11:41:28.785673Z", "2026-12-02T12:00:00Z"),
    ("01a21707-a22e-7fd8-8cc7-1eec5ff941e2", "402-061", "Система анализа безопасности разрабатываемого ПО (NGFW, PR0027107, PR0027108, PR0027068)", 'ООО КОМПАНИЯ "СИМПЛ"', "г Москва", "2026-11-26T09:05:49.905297Z", "2026-12-08T09:00:00Z"),
    ("01a216a1-3c28-7f4e-98f6-c5a53c5feb7f", "401-936", "Лицензии Java Axiom JDK (лицензии на 12 мес.)", "ТОЧКА", "Свердловская обл", "2026-11-26T07:08:15.112465Z", "2026-12-01T09:00:00Z"),
    ("01a2164c-d5cc-7c03-a898-47d088f49f1d", "401-867", 'ЗП № 1454 на поставку лицензий PT NAD для АО "АльфаСтрахование"', 'АО "АльфаСтрахование"', "г Москва", "2026-11-26T05:27:46.193368Z", "2026-12-07T11:00:00Z"),
    ("01a21292-91af-75c2-95f7-cb6f9341ede4", "401-692", "Лицензия на ПО по управлению наймом персонала", "ВИТА ЛАЙН", "Самарская обл", "2026-11-25T13:12:53.619954Z", "2026-12-02T11:00:00Z"),
    ("01a21210-1ea7-761b-94af-92517e6e85c7", "401-574", "Себряковцемент серверное оборудование 8 печь", "СЕБРЯКОВЦЕМЕНТ", "Волгоградская обл", "2026-11-25T12:23:43.556902Z", "2026-12-04T12:00:00Z"),
    ("01a2126a-4e07-7384-927c-b2fef7490461", "401-651", "Поставка лицензий (функциональной точки) «Оповещения по данным» для платформы SiglaVision", "Т2 МОБАЙЛ", "г Москва", "2026-11-25T11:19:25.120023Z", "2026-12-01T08:00:00Z"),
    ("01a2123d-88b1-70d8-8177-b0c11b426397", "401-604", "Закупка лицензий Kaspersky", "СКБМ", "Московская обл", "2026-11-25T10:28:36.674247Z", "2026-11-27T15:00:00Z"),
]


def test_listing_first_ten_lots_every_field():
    lots = BidzaarSource(None).parse(_page())
    assert len(lots) == 58 and lots.errors == 0
    for lot, (id_, number, title, customer, region, pub, deadline) in zip(lots, EXPECTED, strict=False):
        assert lot.platform == "bidzaar"
        assert lot.external_id == id_
        assert lot.url == f"https://bidzaar.com/app/process/light/{id_}"
        assert lot.title == title
        assert lot.customer_name == customer
        assert lot.customer_inn is None
        assert lot.region == region
        assert lot.nmc is None and lot.nmc_with_vat is None and lot.currency is None
        assert lot.published_at == _dt(pub)
        assert lot.kp_deadline == _dt(deadline)
        assert lot.procedure_type is None
        assert lot.msp_only is None
        assert lot.items == () and lot.docs == ()
        assert lot.payment_text is None and lot.contract_text is None and lot.requirements_text is None
        assert lot.delivery_text is None and lot.kp_validity_text is None
        assert lot.raw["number"] == number
        assert lot.evidence["kp_deadline"].quote == f"acceptanceEndDate: {deadline}"


def test_open_ended_registry_has_no_deadline():
    lots = BidzaarSource(None).parse(_page())
    assert sum(1 for lot in lots if lot.kp_deadline is None) == 11
    assert all("kp_deadline" not in lot.evidence for lot in lots if lot.kp_deadline is None)


def _listing_lot(id_: str) -> LotCandidate:
    return LotCandidate(platform="bidzaar", external_id=id_, url=f"https://bidzaar.com/app/process/light/{id_}",
                        title="t", customer_name="c", raw={})


def _mock_card(router: respx.Router, id_: str, version: str) -> None:
    router.get(f"{API}/{id_}/main-view").mock(
        return_value=httpx.Response(200, content=(FIX / f"card-{id_}-main-view.json").read_bytes()))
    router.get(f"{API}/{id_}/versions/{version}/positions").mock(
        return_value=httpx.Response(200, content=(FIX / f"card-{id_}-positions.json").read_bytes()))


@pytest.mark.asyncio
async def test_card_with_start_price_gives_items_nmc_payment_docs():
    id_ = "01a20c0b-2723-7dc8-8c9e-dff88cf99873"
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        _mock_card(router, id_, "01a20c0b-2757-7079-bd92-9e54c1fb2b45")
        lot = await BidzaarSource(client).fetch_card(_listing_lot(id_))
    assert len(lot.items) == 1
    item = lot.items[0]
    assert item.name.startswith("Антивирус Kaspersky Endpoint Security для бизнеса - Стандартный")
    assert "KL4863RAWFR" in item.name
    assert item.qty == Decimal("1850.000") and item.unit == "шт" and item.unit_price == Decimal("1580.82")
    assert lot.nmc == Decimal("2924517.00")  # 1850 * 1580.82
    assert lot.nmc_with_vat is None
    assert lot.currency == "RUB"
    assert lot.payment_text == "постоплата (с отсрочкой платежа на 30 календарных дней)"
    assert lot.requirements_text.startswith("Предмет закупки: ПО Kaspersky Endpoint Security")
    assert lot.evidence["payment_text"].source == "card"
    assert [d.name for d in lot.docs] == ["Сертификат Kaspersky Certificate 36B4-251226-074914-556-593.pdf"]
    assert lot.docs[0].url == "https://bidzaar.com/api/filestorage/files/download/bb07f8a6-c4c4-4eaa-a536-3cc8b5ab7272"
    assert lot.title == "t" and lot.customer_name == "c"  # listing fields survive


@pytest.mark.asyncio
async def test_card_without_prices_keeps_nmc_unknown():
    id_ = "01a1e977-4f04-74a4-b62a-4caf48d07753"
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        _mock_card(router, id_, "01a1e977-4f09-7192-89e8-3976bc49c3fc")
        lot = await BidzaarSource(client).fetch_card(_listing_lot(id_))
    assert lot.nmc is None
    assert [(i.qty, i.unit_price) for i in lot.items] == [(Decimal("11103.000"), None)] * 2
    assert lot.payment_text == "отсрочка платежа 30/60 дней с даты подписания УПД."
    assert lot.contract_text == "Договор заключается по форме Исполнителя с включением всех правок со стороны ООО \"ДМ\"."
    assert len(lot.docs) == 6 and lot.docs[-1].name == "Форма КП_ПО Касперский.xlsx"


@pytest.mark.asyncio
async def test_positions_forbidden_keeps_card_without_items():
    id_ = "01a20e02-9d05-778e-98f2-3b0fd089c143"
    async with respx.mock() as router, httpx.AsyncClient() as client:
        router.get(f"{API}/{id_}/main-view").mock(
            return_value=httpx.Response(200, content=(FIX / f"card-{id_}-main-view.json").read_bytes()))
        router.get(url__regex=r".*/positions$").mock(return_value=httpx.Response(403))
        lot = await BidzaarSource(client).fetch_card(_listing_lot(id_))
    assert lot.items == ()
    assert lot.payment_text == "постоплата в течение 14 дней с момента поставки"
    assert len(lot.docs) == 2


@pytest.mark.asyncio
async def test_iter_pages_sends_paging_and_status_filter():
    seen = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            seen.append(request.url.params)
            return httpx.Response(200, json={"items": [], "totalCount": 0})
        router.get(LISTING_URL).mock(side_effect=reply)
        pages = [p async for p in BidzaarSource(client, words=("лицензии",)).iter_pages({})]
    assert len(pages) == 1 and pages[0].next_cursor == {"i": 0, "page": 1}
    params = seen[0]
    assert params["paging.page"] == "1" and params["paging.size"] == "100"
    assert params["search"] == "лицензии"
    assert params["filters[0].field"] == "status" and params["filters[0].value"] == "1"


@pytest.mark.asyncio
async def test_card_deadline_replaces_the_listing_deadline_with_its_own_quote():
    id_ = "01a20c0b-2723-7dc8-8c9e-dff88cf99873"
    listing = dataclasses.replace(_listing_lot(id_), kp_deadline=_dt("2026-11-29T07:00:00Z"),
                                  evidence={"kp_deadline": "acceptanceEndDate: 2026-11-29T07:00:00Z"})
    async with respx.mock(assert_all_called=True) as router, httpx.AsyncClient() as client:
        _mock_card(router, id_, "01a20c0b-2757-7079-bd92-9e54c1fb2b45")
        lot = await BidzaarSource(client).fetch_card(listing)
    assert lot.kp_deadline == _dt("2026-11-30T07:00:00Z")
    assert lot.evidence["kp_deadline"].source == "card"
    assert lot.evidence["kp_deadline"].quote == "parameters.acceptanceEndDate: 2026-11-30T07:00:00Z"


@pytest.mark.asyncio
async def test_card_without_deadline_keeps_the_listing_pair():
    id_ = "01a20e02-9d05-778e-98f2-3b0fd089c143"
    card = json.loads((FIX / f"card-{id_}-main-view.json").read_bytes())
    card["parameters"]["acceptanceEndDate"] = None
    listing = dataclasses.replace(_listing_lot(id_), kp_deadline=_dt("2026-11-29T07:00:00Z"),
                                  evidence={"kp_deadline": "acceptanceEndDate: 2026-11-29T07:00:00Z"})
    async with respx.mock() as router, httpx.AsyncClient() as client:
        router.get(f"{API}/{id_}/main-view").mock(return_value=httpx.Response(200, json=card))
        router.get(url__regex=r".*/positions$").mock(return_value=httpx.Response(403))
        lot = await BidzaarSource(client).fetch_card(listing)
    assert lot.kp_deadline == _dt("2026-11-29T07:00:00Z")
    assert lot.evidence["kp_deadline"].quote == "acceptanceEndDate: 2026-11-29T07:00:00Z"
    assert lot.evidence["kp_deadline"].source == "listing"


async def _scan(words, cursor, total: dict[str, int], **kwargs):
    """Serve `total[word]` real listing rows per word, `paging.size` per page."""
    rows = json.loads((FIX / "listing.json").read_bytes())["items"]
    pool = rows * 20
    seen: list[tuple[str, int]] = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            word, page = request.url.params["search"], int(request.url.params["paging.page"])
            size = int(request.url.params["paging.size"])
            seen.append((word, page))
            n = total.get(word, 0)
            return httpx.Response(200, json={"items": pool[(page - 1) * size:min(page * size, n)], "totalCount": n})
        router.get(LISTING_URL).mock(side_effect=reply)
        source = BidzaarSource(client, words=words, limiter=RateLimiter(1000), **kwargs)
        pages = [p async for p in source.iter_pages(cursor)]
    return seen, pages


@pytest.mark.asyncio
async def test_iter_pages_follows_pagination():
    seen, pages = await _scan(("a", "b"), {}, {"a": 230, "b": 5})
    assert seen == [("a", 1), ("a", 2), ("a", 3), ("b", 1)]
    assert [p.next_cursor for p in pages] == [{"i": 0, "page": 2}, {"i": 0, "page": 3}, {"i": 1, "page": 1},
                                             {"i": 0, "page": 1}]
    third = BidzaarSource(None).parse(pages[2])
    assert len(third) == 30 and third.errors == 0


@pytest.mark.asyncio
async def test_iter_pages_page_budget_ends_the_run_and_the_cursor_resumes_it():
    seen, pages = await _scan(("a", "b"), {}, {"a": 1000, "b": 5})
    assert seen == [("a", p) for p in range(1, 6)]
    assert pages[-1].next_cursor == {"i": 0, "page": 6}
    seen, pages = await _scan(("a", "b"), pages[-1].next_cursor, {"a": 1000, "b": 5})
    assert seen == [("a", p) for p in range(6, 11)] + [("b", 1)]  # page 10 is the last of 1000 rows
    assert pages[-1].next_cursor == {"i": 0, "page": 1}


@pytest.mark.asyncio
async def test_iter_pages_resumes_and_restarts_after_a_completed_scan():
    seen, _ = await _scan(("a", "b", "c"), {"i": 2, "page": 1}, {})
    assert seen == [("c", 1)]
    seen, _ = await _scan(("a", "b"), {"i": 5, "page": 2}, {})
    assert seen == [("a", 1), ("b", 1)]


def test_descriptor():
    assert DESCRIPTOR.id == "bidzaar" and DESCRIPTOR.transport == "direct"
    assert "bidzaar.com" in DESCRIPTOR.allowlist
