"""Сбербанк-АСТ УТП (+ СберB2B rows of the same feed): Elasticsearch listing from a captured fixture."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.core.models import LotCandidate, SourcePage
from mprobot.sources.base import ParseDriftError, SourceError
from mprobot.sources.platforms.utp_sbast import DESCRIPTOR, SEARCH_URL, UtpSbastSource

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "utp_sbast"


def _src(client=None, queries=("лицензии",)) -> UtpSbastSource:
    return UtpSbastSource(client, queries=queries, wait=wait_none())


def _lots() -> dict[str, LotCandidate]:
    page = SourcePage(payload=(FIX / "listing.json").read_bytes(), page_number=1)
    return {lot.external_id: lot for lot in _src().parse(page)}


def _with_hits(mutate) -> bytes:
    env = json.loads((FIX / "listing.json").read_bytes())
    es = json.loads(env["data"]["Data"]["data"])
    mutate(es)
    env["data"]["Data"]["data"] = json.dumps(es, ensure_ascii=False)
    return json.dumps(env, ensure_ascii=False).encode()


def test_purchases_kept_sales_and_44fz_mirrors_skipped():
    lots = _lots()
    assert set(lots) == {
        "63ae6faf-de0c-4291-8b1c-03021ac4f87c", "3b83b1fc-8fce-4509-824f-56f4ef734aaf",
        "22acf55c-8f4d-4a86-9a2d-895113cd6640", "d485bb87-e163-4cf5-8b6e-38ec0c13de8c",
        "5dabde89-fe8a-4c44-a933-bb45dccff31c", "63e94cce-7f07-4884-997f-b6f11caf79eb",
        "3371284", "3371279", "3371281", "3371244", "3371282",
    }
    for lot in lots.values():
        assert lot.platform == "utp_sbast"
        assert lot.title and lot.customer_name and lot.procedure_type
        assert lot.kp_deadline.tzinfo is not None and lot.published_at.tzinfo is not None
        assert lot.items == () and lot.nmc_with_vat is None


def test_sberb2b_row_every_field():
    lot = _lots()["d485bb87-e163-4cf5-8b6e-38ec0c13de8c"]
    assert lot.url == "https://sberb2b.ru/needs/d485bb87-e163-4cf5-8b6e-38ec0c13de8c"
    assert lot.raw["feed"] == "sberb2b" and lot.raw["feed_title"] == "СберB2B"
    assert lot.procedure_type.startswith("СберB2B: ")
    assert lot.nmc == Decimal("500000.00") and lot.currency == "RUB"
    assert lot.published_at == datetime(2026, 8, 10, 6, 22, tzinfo=UTC)
    assert lot.kp_deadline == datetime(2026, 8, 11, 7, 30, tzinfo=UTC)
    assert lot.msp_only is False
    assert lot.customer_inn is None  # the feed carries no INN
    assert lot.evidence["kp_deadline"].quote == "11.08.2026 10:30"


def test_zero_amount_is_hidden_price():
    lot = _lots()["63ae6faf-de0c-4291-8b1c-03021ac4f87c"]
    assert lot.nmc is None and lot.currency is None


def test_utp_commercial_row_every_field():
    lots = _lots()
    lot = lots["3371284"]
    assert lot.raw["feed"] == "utp" and lot.raw["section"] == "Торги коммерческих заказчиков"
    assert lot.url.startswith("https://utp.sberbank-ast.ru/VIP/NBT/PurchaseView/")
    assert lot.nmc == Decimal("3616493.00")
    assert lot.msp_only is None  # IsSMP null
    assert lot.kp_deadline == datetime(2026, 8, 11, 10, 0, tzinfo=UTC)
    assert not lot.procedure_type.startswith("СберB2B")
    assert lots["3371281"].msp_only is True


def test_server_refusal_is_typed_error():
    page = SourcePage(payload=(FIX / "error_envelope.json").read_bytes(), page_number=1)
    with pytest.raises(SourceError):
        _src().parse(page)


def test_not_json_and_found_but_empty_are_drift():
    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=b"<html>", page_number=1))

    def empty(es):
        es["hits"]["hits"] = []

    with pytest.raises(ParseDriftError):
        _src().parse(SourcePage(payload=_with_hits(empty), page_number=1))


def test_honest_empty_is_zero_lots():
    def empty(es):
        es["hits"]["hits"] = []
        es["hits"]["total"]["value"] = 0

    assert list(_src().parse(SourcePage(payload=_with_hits(empty), page_number=1))) == []


def test_untrusted_url_is_row_error():
    def bad(es):
        es["hits"]["hits"][0]["_source"]["objectHrefTerm"] = "https://evil.example/x"

    result = _src().parse(SourcePage(payload=_with_hits(bad), page_number=1))
    assert result.errors == 1


@respx.mock
async def test_iter_pages_one_window_per_word_and_cursor_wraps():
    route = respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, content=(FIX / "listing.json").read_bytes()))
    async with httpx.AsyncClient() as client:
        src = _src(client, queries=("лицензии", "ПО", "Kaspersky"))
        pages = [p async for p in src.iter_pages({"i": 0})]
    xml = [parse_qs(call.request.content.decode())["xmlData"][0] for call in route.calls]
    assert len(xml) == 2  # two-char word skipped
    assert "<value>лицензии</value>" in xml[0] and "<value>Kaspersky</value>" in xml[1]
    assert [p.next_cursor for p in pages] == [{"i": 1}, {"i": 0}]


@respx.mock
async def test_iter_pages_resumes_from_cursor():
    route = respx.post(SEARCH_URL).mock(
        return_value=httpx.Response(200, content=(FIX / "listing.json").read_bytes()))
    async with httpx.AsyncClient() as client:
        pages = [p async for p in _src(client, queries=("лицензии", "Kaspersky")).iter_pages({"i": 1})]
    assert len(route.calls) == 1 and pages[0].next_cursor == {"i": 0}


def test_descriptor_is_ru_with_allowlist():
    from mprobot.sources.registry import load_descriptors

    assert load_descriptors()["utp_sbast"] is DESCRIPTOR
    assert DESCRIPTOR.transport == "ru"
    assert "utp.sberbank-ast.ru" in DESCRIPTOR.allowlist


def test_renamed_sections_and_new_statuses_do_not_count_as_row_errors():
    from mprobot.sources.platforms.utp_sbast import _purchase_like

    assert _purchase_like("Закупки и продажи") and _purchase_like("Закупки ПАО Сбербанк")
    assert _purchase_like("Новые торги коммерческих заказчиков")
    assert not _purchase_like("Продажа имущества") and not _purchase_like(None)



def test_a_lot_without_a_deadline_is_kept_with_an_unknown_deadline():
    def drop_deadlines(es):
        for hit in es["hits"]["hits"]:
            hit["_source"]["RequestDate"] = None

    lots = list(_src().parse(SourcePage(payload=_with_hits(drop_deadlines), page_number=1)))
    assert lots and all(lot.kp_deadline is None for lot in lots)
