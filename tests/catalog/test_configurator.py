"""Configurator fetch: request shapes and parsing from real captured responses (no live network)."""

import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import respx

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
)
from mprobot.catalog.load import offer_values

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
    assert any(x["vat"] == 0.22 for x in rows) or all(x["vat"] is None for x in rows)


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
