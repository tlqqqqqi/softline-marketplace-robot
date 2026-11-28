"""Курганская обл. small purchases (Keysystems grid + CSRF bootstrap), on real captures."""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from mprobot.core.models import SourcePage
from mprobot.sources.base import RateLimitError, TransportError
from mprobot.sources.http import RateLimiter
from mprobot.sources.platforms.kurgan import DESCRIPTOR, KurganSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "kurgan"
YEKT = ZoneInfo("Asia/Yekaterinburg")
BASE = "https://zakupki.45fin.ru/smallpurchases/GzwSP"


def _page(name: str) -> SourcePage:
    return SourcePage(payload=(FIX / name).read_bytes(), page_number=1)


def test_all_thirty_active_lots_every_field():
    rows = json.loads((FIX / "listing-newest.json").read_bytes())["items"]
    lots = KurganSource(None).parse(_page("listing-newest.json"))
    assert len(lots) == 30 and lots.errors == 0
    first = lots[0]
    assert first.external_id == "ИМЗ-2026-015310"
    assert first.title == "Поставка шпателя медицинского, стерильного"
    assert first.customer_name == "ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ «МЕЖРАЙОННАЯ БОЛЬНИЦА № 1»"
    assert first.nmc == Decimal("20000.00")
    assert first.kp_deadline == datetime(2026, 11, 30, 14, 0, tzinfo=YEKT)
    assert first.raw["okpd2_codes"] == "32.50.13.190"
    for lot, row in zip(lots, rows, strict=True):
        assert lot.platform == "kurgan" and lot.region == "Курганская область"
        assert lot.url == f"https://zakupki.45fin.ru/smallpurchases/#{row['number']}"
        assert lot.title == " ".join(row["name"].split())
        assert lot.customer_name == " ".join(row["uchr_sname"].split())
        assert lot.nmc == Decimal(row["summa"]) and lot.currency == "RUB"
        assert lot.kp_deadline == datetime.strptime(row["collecting_enddate"], "%d.%m.%Y %H:%M").replace(tzinfo=YEKT)
        assert lot.published_at == datetime.strptime(row["pub_date"], "%d.%m.%Y").replace(tzinfo=YEKT)
        assert lot.procedure_type == f"Малая закупка ({row['reestr_type']}-ФЗ)"
        assert lot.customer_inn is None and lot.msp_only is None and lot.nmc_with_vat is None
        assert lot.items == () and lot.docs == ()
        assert lot.payment_text is None and lot.contract_text is None and lot.requirements_text is None
        assert lot.delivery_text is None and lot.kp_validity_text is None


def test_closed_software_rows_are_skipped():
    lots = KurganSource(None).parse(_page("listing-mixed.json"))
    assert len(lots) == 0 and lots.errors == 0


@pytest.mark.asyncio
async def test_iter_pages_bootstraps_token_and_cookie():
    seen = []
    async with respx.mock() as router, httpx.AsyncClient() as client:
        router.get(f"{BASE}/NoticesGrid").mock(return_value=httpx.Response(
            200, content=(FIX / "grid.html").read_bytes(), headers={"set-cookie": "ebudget_forg_x=abc; Path=/"}))

        def reply(request):
            seen.append(request)
            page = json.loads(request.content)["settings"]["page"]
            data = json.loads((FIX / "listing-newest.json").read_bytes())
            data["totalRows"], data["page"] = 45, page  # 30 real rows, then a short second page of 15
            data["items"] = data["items"] if page == 0 else data["items"][:15]
            return httpx.Response(200, json=data)
        router.post(f"{BASE}/NoticesJson").mock(side_effect=reply)
        source = KurganSource(client, words=("лиценз", "ViPNet"), limiter=RateLimiter(1000))
        pages = [p async for p in source.iter_pages({})]
    assert [json.loads(r.content)["settings"]["page"] for r in seen] == [0, 1, 0, 1]
    assert len(pages) == 4 and len(seen) == 4  # one token bootstrap for the whole run
    assert [p.next_cursor for p in pages] == [{"i": 0, "page": 2}, {"i": 1, "page": 1}, {"i": 1, "page": 2},
                                             {"i": 0, "page": 1}]
    assert seen[0].headers["RequestVerificationToken"].startswith("CfDJ8IEiGsDd44tJ")
    assert "ebudget_forg_x=abc" in seen[0].headers["cookie"]
    assert json.loads(seen[1].content)["settings"]["rp"] == 30


@pytest.mark.asyncio
async def test_missing_token_is_a_transport_error():
    async with respx.mock() as router, httpx.AsyncClient() as client:
        router.get(f"{BASE}/NoticesGrid").mock(return_value=httpx.Response(200, content=b"<html>login</html>"))
        with pytest.raises(TransportError, match="antiforgery"):
            [p async for p in KurganSource(client).iter_pages({})]


def test_descriptor():
    assert DESCRIPTOR.transport == "ru" and DESCRIPTOR.allowlist == frozenset({"zakupki.45fin.ru"})


@pytest.mark.asyncio
async def test_429_backs_off_then_continues_and_gives_up_after_the_last_step():
    waits, calls = [], []

    async def fake_sleep(s):
        waits.append(s)

    async with respx.mock() as router, httpx.AsyncClient() as client:
        router.get(f"{BASE}/NoticesGrid").mock(return_value=httpx.Response(
            200, content=(FIX / "grid.html").read_bytes()))
        data = json.loads((FIX / "listing-newest.json").read_bytes())
        data["totalRows"] = 30

        def reply(request):
            calls.append(1)  # word 1: two 429s then ok; word 2: 429 every time
            if len(calls) in (1, 2) or len(calls) >= 4:
                return httpx.Response(429)
            return httpx.Response(200, json=data)
        router.post(f"{BASE}/NoticesJson").mock(side_effect=reply)
        source = KurganSource(client, words=("лиценз", "ViPNet"), limiter=RateLimiter(1000), sleep=fake_sleep)
        pages = []
        with pytest.raises(RateLimitError):
            async for p in source.iter_pages({}):
                pages.append(p)
    assert len(pages) == 1 and pages[0].next_cursor == {"i": 1, "page": 1}  # kept: the run stays partial
    assert waits == [10.0, 30.0, 10.0, 30.0, 60.0]
    assert len(calls) == 7


def test_default_pacing_is_polite():
    assert KurganSource(None).limiter._rate <= 0.34
