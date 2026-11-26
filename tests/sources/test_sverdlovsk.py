"""Свердловская обл. small purchases (Keysystems grid), on real NoticesJson captures."""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from mprobot.core.models import SourcePage
from mprobot.sources.http import RateLimiter
from mprobot.sources.platforms.sverdlovsk import DESCRIPTOR, SverdlovskSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "sverdlovsk"
YEKT = ZoneInfo("Asia/Yekaterinburg")
URL = "https://torgi.egov66.ru/smallpurchases/GzwSP/NoticesJson"


def _page(name: str) -> SourcePage:
    return SourcePage(payload=(FIX / name).read_bytes(), page_number=1)


def _local(s: str) -> datetime:
    fmt = "%d.%m.%Y %H:%M" if " " in s else "%d.%m.%Y"
    return datetime.strptime(s, fmt).replace(tzinfo=YEKT)


def test_first_lot_spelled_out():
    lot = SverdlovskSource(None).parse(_page("listing-newest.json"))[0]
    assert lot.platform == "sverdlovsk"
    assert lot.external_id == "ИМЗ-2026-2-223-014354"
    assert lot.url == "https://torgi.egov66.ru/smallpurchases/#ИМЗ-2026-2-223-014354"
    assert lot.title == "Поставка материалов для фиксации брекетов"
    assert lot.customer_name.startswith("ГОСУДАРСТВЕННОЕ АВТОНОМНОЕ УЧРЕЖДЕНИЕ ЗДРАВООХРАНЕНИЯ")
    assert lot.region == "Свердловская область"
    assert lot.nmc == Decimal("144840.00") and lot.currency == "RUB" and lot.nmc_with_vat is None
    assert lot.kp_deadline == datetime(2026, 12, 1, 0, 1, tzinfo=YEKT)
    assert lot.published_at == datetime(2026, 11, 27, tzinfo=YEKT)
    assert lot.procedure_type == "Малая закупка (223-ФЗ)"


def test_all_thirty_active_lots_every_field():
    rows = json.loads((FIX / "listing-newest.json").read_bytes())["items"]
    lots = SverdlovskSource(None).parse(_page("listing-newest.json"))
    assert len(lots) == 30 and lots.errors == 0
    for lot, row in zip(lots, rows, strict=True):
        assert lot.external_id == row["number"]
        assert lot.title == " ".join(row["name"].split())
        assert lot.customer_name == " ".join(row["uchr_sname"].split())
        per_unit = row["wt_edizm"] == "1"
        assert lot.nmc == (None if per_unit else Decimal(row["summa"]))
        assert lot.currency == (None if per_unit else "RUB")
        date_only = " " not in row["collecting_enddate"]
        assert lot.kp_deadline == (None if date_only else _local(row["collecting_enddate"]))
        assert ("kp_deadline" in lot.evidence) is not date_only
        assert lot.published_at == _local(row["pub_date"])
        assert lot.procedure_type == f"Малая закупка ({row['reestr_type']}-ФЗ)"
        assert lot.customer_inn is None and lot.msp_only is None and lot.nmc_with_vat is None
        assert lot.items == () and lot.docs == ()
        assert lot.payment_text is None and lot.contract_text is None and lot.requirements_text is None
        assert lot.delivery_text is None and lot.kp_validity_text is None
        assert lot.raw == row


def test_date_only_deadline_is_unknown_and_kept_raw():
    lots = SverdlovskSource(None).parse(_page("listing-newest.json"))
    lot = next(lot for lot in lots if lot.external_id == "ИМЗ-2026-2-223-014246")
    assert lot.kp_deadline is None  # «02.12.2026» has no cutoff time: never an invented midnight
    assert lot.raw["collecting_enddate"] == "02.12.2026"
    assert "kp_deadline" not in lot.evidence


def test_per_unit_price_is_not_an_nmc():
    lots = SverdlovskSource(None).parse(_page("listing-newest.json"))
    per_unit = [lot for lot in lots if lot.raw["wt_edizm"] == "1"]
    assert len(per_unit) == 4 and all(lot.nmc is None and "nmc" not in lot.evidence for lot in per_unit)


def test_closed_rows_are_skipped():
    lots = SverdlovskSource(None).parse(_page("listing-mixed.json"))
    assert len(lots) == 0 and lots.errors == 0


@pytest.mark.asyncio
async def test_iter_pages_posts_word_filter_without_token():
    seen = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            seen.append(request)
            data = json.loads((FIX / "listing-newest.json").read_bytes())
            data["totalRows"] = len(data["items"])  # the word matched these 30 rows only
            return httpx.Response(200, json=data)
        router.post(URL).mock(side_effect=reply)
        source = SverdlovskSource(client, words=("лиценз",), limiter=RateLimiter(1000))
        pages = [p async for p in source.iter_pages({})]
    assert len(pages) == 1 and pages[0].next_cursor == {"i": 0, "page": 1}  # 30 of 30 rows: scan complete
    assert body_page(seen[0]) == 0
    body = json.loads(seen[0].content)
    assert body["settings"]["rp"] == 100 and body["settings"]["sortField"] == "pub_date"
    assert body["settings"]["localFilter"][0]["value"] == "лиценз"
    assert "RequestVerificationToken" not in seen[0].headers


def test_descriptor():
    assert DESCRIPTOR.transport == "ru" and DESCRIPTOR.allowlist == frozenset({"torgi.egov66.ru"})


def body_page(request) -> int:
    return json.loads(request.content)["settings"]["page"]


def _rows() -> list[dict]:
    return json.loads((FIX / "listing-newest.json").read_bytes())["items"]


async def _scan(words: tuple[str, ...], cursor: dict, total: dict[str, int]):
    """Serve each word `total[word]` real rows, 100 per page, the way NoticesJson pages them."""
    seen: list[tuple[str, int]] = []
    pool = _rows() * 20
    async with respx.mock() as router, httpx.AsyncClient() as client:
        def reply(request):
            settings = json.loads(request.content)["settings"]
            word, page = settings["localFilter"][0]["value"], settings["page"]
            seen.append((word, page))
            n = total.get(word, 0)
            items = pool[page * 100:min((page + 1) * 100, n)]
            return httpx.Response(200, json={"totalRows": n, "page": page, "totalAmount": 0, "items": items})
        router.post(URL).mock(side_effect=reply)
        source = SverdlovskSource(client, words=words, limiter=RateLimiter(1000))
        pages = [p async for p in source.iter_pages(cursor)]
    return seen, pages


@pytest.mark.asyncio
async def test_iter_pages_follows_pagination_and_records_word_and_page():
    seen, pages = await _scan(("a", "b"), {}, {"a": 250, "b": 30})
    assert seen == [("a", 0), ("a", 1), ("a", 2), ("b", 0)]
    assert [p.next_cursor for p in pages] == [{"i": 0, "page": 2}, {"i": 0, "page": 3}, {"i": 1, "page": 1},
                                             {"i": 0, "page": 1}]
    second = SverdlovskSource(None).parse(pages[1])
    assert len(second) == 100 and second.errors == 0  # page 2 rows parse like page 1


@pytest.mark.asyncio
async def test_iter_pages_stops_a_word_at_the_page_budget():
    seen, pages = await _scan(("a", "b"), {}, {"a": 2000, "b": 0})
    assert seen == [("a", 0), ("a", 1), ("a", 2), ("a", 3), ("a", 4), ("b", 0)]
    assert pages[4].next_cursor == {"i": 1, "page": 1}  # older (closed) rows past the budget are skipped


@pytest.mark.asyncio
async def test_iter_pages_resumes_a_partial_scan_from_the_cursor():
    seen, pages = await _scan(("a", "b", "c"), {"i": 1, "page": 2}, {"b": 150, "c": 10})
    assert seen == [("b", 1), ("c", 0)]
    assert [p.next_cursor for p in pages] == [{"i": 2, "page": 1}, {"i": 0, "page": 1}]


@pytest.mark.asyncio
async def test_iter_pages_after_a_completed_scan_starts_over():
    seen, _ = await _scan(("a", "b"), {"i": 0, "page": 1}, {})
    assert seen == [("a", 0), ("b", 0)]
    seen, _ = await _scan(("a", "b"), {"i": 9, "page": 4}, {})
    assert seen == [("a", 0), ("b", 0)]
