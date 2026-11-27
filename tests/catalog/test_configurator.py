"""Configurator fetch: request shapes and parsing from real captured responses (no live network)."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from mprobot.catalog import configurator as conf_mod
from mprobot.catalog.configurator import (
    COLLECTION_URL,
    RESULT_URL,
    ConfiguratorBlocked,
    ConfiguratorFamily,
    discover_family,
    fetch_all,
    fetch_family,
    rows_from_collection,
    rows_from_result,
    simple_filter_sets,
    write_output,
)
from mprobot.catalog.load import load_catalog, offer_values, read_jsonl

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "catalog"
FAM_DRWEB = {"vendor": "Доктор Веб", "vendor_slug": "drweb", "family_slug": "drweb-desktop-security-suite",
             "family_title": "Dr.Web Desktop Security Suite", "shape": "configurator", "offer_count": 2952,
             "url": "https://store.softline.ru/drweb/drweb-desktop-security-suite/",
             "source_file": "page_drweb_desktop_security_suite.html.gz"}
FAM_ASTRA = {"vendor": "Группа Астра", "vendor_slug": "astralinux", "family_slug": "astra-linux-special-edition",
             "family_title": "Astra Linux Special Edition", "shape": "configurator_only", "offer_count": 803,
             "url": "https://store.softline.ru/astralinux/astra-linux-special-edition/",
             "source_file": "page_astra_linux_special_edition.html.gz"}


def _drweb() -> ConfiguratorFamily:
    return discover_family(FAM_DRWEB, FIX)


def _astra() -> ConfiguratorFamily:
    return discover_family(FAM_ASTRA, FIX)


def test_discover_reads_family_id_and_filter_groups_from_the_page():
    fam = _drweb()
    assert fam.kind == "simple" and fam.family_id == 4069
    assert fam.groups == {"211": ["2812972", "831"], "250554": ["2812487", "2812485"],
                          "212": ["2268941", "2268940", "2270680"]}
    sets = simple_filter_sets(fam)
    assert len(sets) == 12 and len({tuple(sorted(s.items())) for s in sets}) == 12
    astra = _astra()
    assert astra.kind == "wizard" and astra.family_id == 121231


def test_collection_rows_have_the_catalog_schema():
    payload = json.loads((FIX / "simple_collection_drweb.json").read_text())
    rows = rows_from_collection(_drweb(), payload)
    assert len(rows) == 6
    r = rows[0]
    assert r["sku"].startswith("LBW-BC-24M-") and r["licence_id"] and r["price"] > 0
    assert r["vat"] == 0 and r["min_qty"] == 1 and r["max_qty"] == 1 and r["source"] == "configurator"
    assert r["full_name"].startswith("Dr.Web Desktop Security Suite: ")
    assert r["url"] == f"https://store.softline.ru/drweb/{r['sku'].lower()}-{r['licence_id']}/"
    v = offer_values(r, "s", datetime(2026, 11, 27, tzinfo=UTC))
    assert v["term_months"] == 24 and v["license_type"] == "new" and v["raw"]["seats"]


def test_result_rows_from_the_wizard_endpoint():
    payload = json.loads((FIX / "configurator_result_astra.json").read_text())
    rows = rows_from_result(_astra(), payload)
    assert len(rows) == sum(len(m["licenses"]) for m in payload["models"])
    r = rows[0]
    assert r["sku"] == "OS2001X8618DIG000WS01-SO12" and r["licence_id"] == 488097 and r["price"] == 21900
    assert r["url"] == "https://store.softline.ru/astralinux/os2001x8618dig000ws01-so12-488097/"
    assert r["vendor_slug"] == "astralinux" and r["family_slug"] == "astra-linux-special-edition"
    assert r["full_name"].startswith("Astra Linux Special Edition 1.8")
    assert any(x["vat"] == Decimal("0.22") for x in rows) or all(x["vat"] is None for x in rows)


@respx.mock
async def test_fetch_simple_family_walks_every_filter_combination_politely():
    payload = json.loads((FIX / "simple_collection_drweb.json").read_text())
    route = respx.get(COLLECTION_URL).mock(return_value=httpx.Response(200, json=payload))
    async with httpx.AsyncClient() as client:
        rows, used = await fetch_family(client, _drweb(), budget=100, rate=1000.0)
    assert used == 12 and route.call_count == 12
    q = parse_qs(str(route.calls[0].request.url).split("?", 1)[1])
    assert q["family_id"] == ["4069"] and {"filter[211][]", "filter[250554][]", "filter[212][]"} <= set(q)
    assert len(rows) == 6  # identical payloads collapse by licence id


@respx.mock
async def test_fetch_wizard_family_posts_filters_and_stops_at_budget():
    payload = json.loads((FIX / "configurator_result_astra.json").read_text())
    route = respx.post(RESULT_URL).mock(return_value=httpx.Response(200, json=payload))
    async with httpx.AsyncClient() as client:
        rows, used = await fetch_family(client, _astra(), budget=5, rate=1000.0)
    assert used == 5 and route.call_count == 5
    first = parse_qs(route.calls[0].request.content.decode())
    assert first == {"family_id": ["121231"]}
    second = parse_qs(route.calls[1].request.content.decode())
    assert second["family_id"] == ["121231"] and "filter_id" in second
    assert any(k.startswith("filter[") and v == ["on"] for k, v in second.items())
    assert rows


@respx.mock
async def test_a_block_page_or_403_stops_the_whole_run():
    respx.post(RESULT_URL).mock(return_value=httpx.Response(200, text="<html>captcha</html>"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(ConfiguratorBlocked):
            await fetch_family(client, _astra(), budget=50, rate=1000.0)
    simple = respx.get(COLLECTION_URL).mock(return_value=httpx.Response(403))
    async with httpx.AsyncClient() as client:
        rows, stats = await fetch_all([_drweb(), _drweb(), _astra()], client=client, rate=1000.0)
    assert rows == [] and simple.call_count == 1 and "_blocked" in stats


@respx.mock
async def test_request_cap_is_never_exceeded_across_families():
    payload = json.loads((FIX / "configurator_result_astra.json").read_text())
    wiz = respx.post(RESULT_URL).mock(return_value=httpx.Response(200, json=payload))
    simple = respx.get(COLLECTION_URL).mock(
        return_value=httpx.Response(200, json=json.loads((FIX / "simple_collection_drweb.json").read_text())))
    async with httpx.AsyncClient() as client:
        _rows, stats = await fetch_all([_drweb(), _astra(), _astra(), _astra()], max_requests=2, client=client,
                                       rate=1000.0)
    assert wiz.call_count + simple.call_count == 2
    assert "_incomplete" in stats  # families skipped for lack of budget


@respx.mock
async def test_zero_budget_sends_nothing_on_either_path():
    wiz = respx.post(RESULT_URL).mock(return_value=httpx.Response(200, json={}))
    simple = respx.get(COLLECTION_URL).mock(return_value=httpx.Response(200, json={}))
    async with httpx.AsyncClient() as client:
        assert await fetch_family(client, _astra(), budget=0, rate=1000.0) == ([], 0)
        assert await fetch_family(client, _drweb(), budget=0, rate=1000.0) == ([], 0)
        await fetch_all([_astra()], max_requests=0, client=client, rate=1000.0)
    assert wiz.call_count == simple.call_count == 0


@respx.mock
async def test_one_rate_limiter_for_the_whole_run(monkeypatch):
    made = []

    class CountingLimiter(conf_mod.RateLimiter):
        def __init__(self, *a, **kw):
            made.append(self)
            super().__init__(*a, **kw)

    monkeypatch.setattr(conf_mod, "RateLimiter", CountingLimiter)
    respx.post(RESULT_URL).mock(return_value=httpx.Response(
        200, json=json.loads((FIX / "configurator_result_astra.json").read_text())))
    async with httpx.AsyncClient() as client:
        await fetch_all([_astra(), _astra(), _astra()], max_requests=6, client=client, rate=1000.0)
    assert len(made) == 1


@respx.mock
async def test_prices_stay_exact_decimals_end_to_end(db_session, tmp_path):
    body = ('{"models": [{"name": "SE 1.8", "licenses": {"1": {"id": 777001, "sku": "OS-EXACT-1", "name": "X", '
            '"price": {"with_discount": 70392.83, "without_discount": 0.1}, "labels": [{"name": "НДС 22%"}]}}}]}')
    respx.post(RESULT_URL).mock(return_value=httpx.Response(200, text=body,
                                                            headers={"content-type": "application/json"}))
    async with httpx.AsyncClient() as client:
        rows, _ = await fetch_family(client, _astra(), budget=1, rate=1000.0)
    assert rows[0]["price"] == Decimal("70392.83") and rows[0]["vat"] == Decimal("0.22")
    out = write_output(rows, tmp_path / "conf.jsonl", complete=True)
    line = out.read_text()
    assert '"price": "70392.83"' in line and '"list_price": "0.1"' in line and '"vat": "0.22"' in line
    assert next(read_jsonl(out))["price"] == "70392.83"
    await load_catalog(db_session, [out])
    from sqlalchemy import text
    got = (await db_session.execute(text("SELECT price, vat FROM catalog_skus WHERE offer_id = '777001'"))).one()
    assert got == (Decimal("70392.83"), Decimal("0.22"))


def test_incomplete_run_keeps_the_last_complete_output(tmp_path):
    out = tmp_path / "conf.jsonl"
    write_output([{"sku": "A", "price": Decimal("1.50")}, {"sku": "B"}], out, complete=True)
    first = out.read_text()
    partial = write_output([{"sku": "A"}], out, complete=False)
    assert out.read_text() == first and partial != out and partial.read_text().count("\n") == 1
    assert not (tmp_path / "conf.jsonl.tmp").exists()


@respx.mock
async def test_transport_error_marks_the_run_incomplete():
    respx.post(RESULT_URL).mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as client:
        _rows, stats = await fetch_all([_astra()], client=client, rate=1000.0)
    assert "_incomplete" in stats and "_blocked" not in stats


@respx.mock
async def test_family_that_runs_out_of_budget_below_its_offer_count_marks_the_run_incomplete():
    payload = json.loads((FIX / "simple_collection_drweb.json").read_text())
    respx.get(COLLECTION_URL).mock(return_value=httpx.Response(200, json=payload))
    async with httpx.AsyncClient() as client:
        rows, stats = await fetch_all([_drweb()], max_requests=5, client=client, rate=1000.0)
    assert rows and len(rows) < FAM_DRWEB["offer_count"]
    assert "_incomplete" in stats and "_blocked" not in stats


@respx.mock
async def test_family_walked_in_full_within_budget_is_complete():
    payload = json.loads((FIX / "simple_collection_drweb.json").read_text())
    respx.get(COLLECTION_URL).mock(return_value=httpx.Response(200, json=payload))
    async with httpx.AsyncClient() as client:
        _rows, stats = await fetch_all([_drweb()], max_requests=100, client=client, rate=1000.0)
    assert "_incomplete" not in stats  # every filter combination asked; the page count is only a hint
