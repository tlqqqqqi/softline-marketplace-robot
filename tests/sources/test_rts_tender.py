"""РТС-тендер: search fragments captured from the page's own signed search; the browser is faked."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from mprobot.core.models import LotItem, SourcePage
from mprobot.sources.base import ParseDriftError, TransportError
from mprobot.sources.browser import BrowserError
from mprobot.sources.platforms.rts_tender import (
    DESCRIPTOR,
    WORDS_PER_RUN,
    RtsTenderSource,
    is_search_response,
)

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "rts_tender"


def _page(name: str) -> SourcePage:
    return SourcePage(payload=(FIX / name).read_bytes(), page_number=1)


class FakeSearcher:
    """Answers each word from a table: bytes = the fragment, Exception = that word failed."""

    def __init__(self, answers: dict[str, bytes | Exception]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    async def __call__(self, queries):
        self.calls.append(list(queries))
        return [(q, self.answers[q]) for q in queries]


def _src(searcher=None, queries=("лицензия",)) -> RtsTenderSource:
    return RtsTenderSource(searcher or FakeSearcher({}), queries=queries)


def test_software_fragment_keeps_only_own_lots_not_eis_duplicates():
    lots = _src().parse(_page("search_software.html"))
    assert lots.errors == 0
    assert [lot.external_id for lot in lots] == ["15470841-3-9-1", "15470840-3-9-1"]


def test_own_small_purchase_every_field():
    lot = {lot.external_id: lot for lot in _src().parse(_page("search_software.html"))}["15470841-3-9-1"]
    assert lot.platform == "rts_tender"
    assert lot.url == "https://www.rts-tender.ru/poisk/id/l15470841-3-9-1/"
    assert lot.title == (
        "программное обеспечения (операционная система Astra Linux Special Edition версии 1.8. «Смоленск»)")
    assert lot.customer_name == "УФСИН РОССИИ ПО ВОЛГОГРАДСКОЙ ОБЛАСТИ"
    assert lot.customer_inn == "3444073790"
    assert lot.region == "Волгоградская область"
    assert lot.nmc == Decimal("119700.00") and lot.currency == "RUB" and lot.nmc_with_vat is None
    assert lot.published_at == datetime(2026, 11, 27, 9, 21, 24, tzinfo=UTC)
    assert lot.kp_deadline == datetime(2026, 11, 30, 9, 20, tzinfo=UTC)
    assert lot.procedure_type == "Запрос цен"
    assert lot.msp_only is None
    assert lot.items == (
        LotItem(name="СИСТЕМЫ ОПЕРАЦИОННЫЕ НА ЭЛЕКТРОННОМ НОСИТЕЛЕ.Программное обеспечение", qty=Decimal("7"),
                unit="шт", okpd2="58.29.11.000"),
    )
    assert lot.docs == ()
    assert lot.raw["section"] == "Закупки малого объема"
    assert lot.raw["etp"] == "ЕАТ"
    assert lot.raw["etp_url"] == "https://agregatoreat.ru/purchases/announcement/5623c0a8-3989-4709-a539-f216f8bd2095/info"
    assert lot.raw["registration_number"] == "100011230126100083"
    assert lot.raw["organizer_name"] == "УФСИН РОССИИ ПО ВОЛГОГРАДСКОЙ ОБЛАСТИ"
    assert lot.raw["organizer_inn"] == "3444073790" and lot.raw["kpp"] == "344401001"
    assert lot.raw["status"] == "Прием заявок"
    assert lot.evidence["nmc"].quote == "119 700,00 ₽"
    assert lot.evidence["kp_deadline"].quote == "30.11.2026 12:20:00 +03:00"


def test_several_items_keep_their_order_quantities_and_okpd2():
    lot = {lot.external_id: lot for lot in _src().parse(_page("search_software.html"))}["15470840-3-9-1"]
    assert lot.customer_inn == "7701113654"
    assert lot.kp_deadline == datetime(2026, 11, 27, 11, 20, tzinfo=UTC)
    assert len(lot.items) >= 3
    assert lot.items[0].name.startswith("ПРОГРАММНОЕ ОБЕСПЕЧЕНИЕ.Методика «Сигнал»")
    assert lot.items[0].qty == Decimal("1") and lot.items[0].unit == "шт" and lot.items[0].okpd2 == "58.29.40.000"
    assert lot.items[2].name.startswith("ДЕМОНСТРАЦИОННОЕ ОБОРУДОВАНИЕ") and lot.items[2].okpd2 == "32.99.53.130"


def test_commercial_lot_with_hidden_price_and_another_status():
    lots = {lot.external_id: lot for lot in _src().parse(_page("search_mebel.html"))}
    assert set(lots) == {"15154289-3-9-1", "15154395-3-9-1", "15154423-3-9-1", "15154434-3-9-1", "4590263-4-12-1"}
    lot = lots["4590263-4-12-1"]
    assert lot.nmc is None and lot.currency is None  # «0,00 ₽» = not disclosed
    assert lot.procedure_type == "Запрос предложений"
    assert lot.raw["section"] == "Коммерческие"
    assert lot.raw["status"] == "Идёт приём заявок"
    assert lot.customer_inn == "7805368914"
    assert lot.items[0] == LotItem(name="Тумба выкатная на 3 ящ 43*55*58", qty=Decimal("2"), unit="шт")
    assert lot.title.startswith("Мебель. ОЗРК, три подразделения.") and "\n" in lot.title


def test_empty_answer_is_an_honest_empty_page():
    assert list(_src().parse(_page("search_empty.html"))) == []


def test_not_the_search_fragment_is_drift():
    with pytest.raises(ParseDriftError, match="AllCount"):
        _src().parse(SourcePage(payload=b"<html><title> Anti-DDoS</title></html>", page_number=1))


def test_count_without_cards_is_drift():
    body = b'<input id="AllCount" name="AllCount" type="hidden" value="12" />'
    with pytest.raises(ParseDriftError, match="no card"):
        _src().parse(SourcePage(payload=body, page_number=1))


def test_only_our_signed_search_response_is_taken():
    url = "https://www.rts-tender.ru/poisk/search/ajaxwithfullmodel"
    assert is_search_response(url, '{"searchQuery":"лицензия","top":10}', "лицензия")
    assert not is_search_response(url, '{"searchQuery":"","top":10}', "лицензия")  # default feed
    assert not is_search_response("https://www.rts-tender.ru/poisk/autocomplete", "лицензия", "лицензия")
    assert not is_search_response(url, None, "лицензия")
    # the page keeps earlier words as tags and ORs them in: that answer is not this word's window
    assert not is_search_response(url, '{"searchQuery":"Kaspersky|лицензия"}', "лицензия")
    assert not is_search_response(url, "not json лицензия", "лицензия")


async def _pages(src, cursor):
    return [page async for page in src.iter_pages(cursor)]


async def test_a_run_searches_one_window_of_words_and_moves_the_cursor():
    words = [f"слово{i}" for i in range(WORDS_PER_RUN + 3)]
    body = (FIX / "search_software.html").read_bytes()
    searcher = FakeSearcher({w: body for w in words})
    src = _src(searcher, queries=words)
    pages = await _pages(src, {})
    assert searcher.calls == [words[:WORDS_PER_RUN]]
    assert len(pages) == WORDS_PER_RUN
    assert [p.next_cursor for p in pages[:-1]] == [None] * (WORDS_PER_RUN - 1)
    assert pages[-1].next_cursor == {"i": WORDS_PER_RUN}
    tail = await _pages(src, pages[-1].next_cursor)
    assert searcher.calls[-1] == words[WORDS_PER_RUN:]
    assert tail[-1].next_cursor == {"i": 0}  # wrapped


async def test_one_failed_word_is_skipped_but_most_failing_fails_the_run():
    words = ["а1а", "б2б", "в3в", "г4г"]
    body = (FIX / "search_empty.html").read_bytes()
    one_bad = FakeSearcher({"а1а": body, "б2б": BrowserError("timeout"), "в3в": body, "г4г": body})
    pages = await _pages(_src(one_bad, queries=words), {})
    assert len(pages) == 3 and pages[-1].next_cursor == {"i": 0}
    two_bad = FakeSearcher({"а1а": body, "б2б": BrowserError("x"), "в3в": BrowserError("y"), "г4г": body})
    with pytest.raises(TransportError, match="2 of 4"):
        await _pages(_src(two_bad, queries=words), {})


async def test_probe_searches_one_word_and_reports():
    body = (FIX / "search_software.html").read_bytes()
    searcher = FakeSearcher({"программное обеспечение": body})
    result = await _src(searcher).probe()
    assert result.ok and "2 lots" in result.detail
    assert searcher.calls == [["программное обеспечение"]]
    failing = FakeSearcher({"программное обеспечение": BrowserError("shield")})
    result = await _src(failing).probe()
    assert not result.ok and "shield" in result.detail


def test_descriptor():
    assert DESCRIPTOR.id == "rts_tender" and DESCRIPTOR.transport == "direct"
    assert "www.rts-tender.ru" in DESCRIPTOR.allowlist
    src = DESCRIPTOR.factory(None, None)
    assert isinstance(src, RtsTenderSource) and src.name == "rts_tender"
