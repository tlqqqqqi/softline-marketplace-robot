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
        assert lot.kp_deadline == _local(row["collecting_enddate"])
        assert lot.published_at == _local(row["pub_date"])
        assert lot.procedure_type == f"Малая закупка ({row['reestr_type']}-ФЗ)"
        assert lot.customer_inn is None and lot.msp_only is None and lot.nmc_with_vat is None
        assert lot.items == () and lot.docs == ()
        assert lot.payment_text is None and lot.contract_text is None and lot.requirements_text is None
        assert lot.delivery_text is None and lot.kp_validity_text is None
        assert lot.raw == row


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
            return httpx.Response(200, content=(FIX / "listing-newest.json").read_bytes())
        router.post(URL).mock(side_effect=reply)
        pages = [p async for p in SverdlovskSource(client, words=("лиценз",)).iter_pages({})]
    assert len(pages) == 1 and pages[0].next_cursor == {"word": 0}
    body = json.loads(seen[0].content)
    assert body["settings"]["rp"] == 100 and body["settings"]["sortField"] == "pub_date"
    assert body["settings"]["localFilter"][0]["value"] == "лиценз"
    assert "RequestVerificationToken" not in seen[0].headers


def test_descriptor():
    assert DESCRIPTOR.transport == "ru" and DESCRIPTOR.allowlist == frozenset({"torgi.egov66.ru"})
