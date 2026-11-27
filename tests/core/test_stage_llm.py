"""Stage handlers classify / read_docs / match on a real test DB, LLM answers recorded via respx."""

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx
from llm_helpers import BIG, FALLBACK, SMALL, make_test_chain, ok, refusal
from sqlalchemy import func, select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.core.docs_text import DocText
from mprobot.core.stage_llm import (
    DocTextCache,
    StageRetry,
    classify_stage,
    default_validate_pick,
    match_stage,
    read_docs_stage,
)
from mprobot.db.models import Analysis, CatalogSku, LlmCall, Lot, LotItem, Match, Platform
from mprobot.llm.calllog import MemoryCallLog
from mprobot.llm.providers import OPENROUTER_URL

SETTINGS = Settings(_env_file=None, openrouter_api_key="sk-test")

CLS = {
    "is_software": True, "vendor": "Kaspersky", "payment_type": "postpay", "payment_days": 10,
    "contract_format": "unknown", "kp_only": True, "msp_only": False, "kp_validity_min_days": None,
    "delivery_days": None, "risks": [], "evidence": [{"field": "payment_days", "quote": "в течение 10 рабочих дней"}],
}


async def _lot(session, *, stage=stages.PREFILTERED, docs=None, items=("Kaspersky Endpoint Security Стандартный",)):
    session.add(Platform(name="fixture", title="Fixture", transport="direct"))
    await session.flush()
    lot = Lot(platform="fixture", external_id="L-1", url="https://p.example/lot/1", title="Лицензии Kaspersky",
              payment_text="Оплата в течение 10 рабочих дней после поставки.", content_hash="h" * 64, stage=stage,
              kp_deadline=datetime.now(UTC) + timedelta(days=3), docs=docs or [],
              evidence={"title": {"quote": "Лицензии Kaspersky", "source": "listing"}})
    session.add(lot)
    await session.flush()
    for position, name in enumerate(items):
        session.add(LotItem(lot_id=lot.id, position=position, name=name, qty=Decimal("40"), unit="шт"))
    await session.flush()
    return lot


class _Log(MemoryCallLog):
    """In-memory log without ids: its fake ids would break the llm_calls foreign keys."""

    async def record(self, rec):
        await super().record(rec)
        return None


def _factory(log, small=SMALL, big=BIG):
    def make(role):
        return make_test_chain(log, primary=small if role == "small" else big,
                               effort=None if role == "small" else "low")
    return make


async def _analysis(session, lot, task):
    return (await session.execute(select(Analysis).where(Analysis.lot_id == lot.id, Analysis.task == task)
                                  .order_by(Analysis.id.desc()))).scalars().first()


@respx.mock
async def test_classify_stage_writes_analysis_evidence_and_advances(db_session):
    route = respx.post(OPENROUTER_URL).mock(return_value=ok(CLS, model=SMALL))
    lot = await _lot(db_session)
    await classify_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()))
    assert lot.stage == stages.CLASSIFIED
    row = await _analysis(db_session, lot, "classify")
    assert row.prompt_version == "classify_v1" and row.lot_hash == lot.content_hash
    assert row.result["status"] == "ok" and row.result["payment_days"] == 10 and row.result["vendor"] == "Kaspersky"
    assert lot.evidence["payment_days"]["source"] == "llm"
    assert lot.evidence["payment_days"]["quote"] == "в течение 10 рабочих дней"
    assert lot.evidence["title"]["source"] == "listing"  # listing evidence is never overwritten
    user = route.calls[0].request.content.decode()
    assert "Kaspersky Endpoint Security" in user  # items reach the prompt
    # idempotent: a rerun replaces its own analysis for this lot version
    lot.stage = stages.PREFILTERED
    await classify_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()))
    count = (await db_session.execute(select(func.count()).select_from(Analysis)
                                      .where(Analysis.lot_id == lot.id, Analysis.task == "classify"))).scalar_one()
    assert count == 1


def _down():
    return httpx.Response(503, json={"error": {"code": "upstream_down"}})


@respx.mock
async def test_classify_stage_outage_retries_then_advances_with_unknowns(db_session):
    route = respx.post(OPENROUTER_URL).mock(side_effect=lambda request: _down())
    lot = await _lot(db_session)
    with pytest.raises(StageRetry, match="classify"):
        await classify_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()))
    assert lot.stage == stages.PREFILTERED  # the worker records the attempt and retries
    assert route.call_count == 2  # one attempt per model in the test chain
    lot.stage_attempts = 2  # last attempt
    await classify_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()))
    assert lot.stage == stages.CLASSIFIED
    row = await _analysis(db_session, lot, "classify")
    assert row.result["status"] == "failed" and row.result["payment_type"] == "unknown"
    assert row.result["needs_check"] is True


@respx.mock
async def test_classify_stage_bad_output_after_fallback_is_not_retried(db_session):
    route = respx.post(OPENROUTER_URL).mock(side_effect=[refusal(SMALL), refusal(FALLBACK)])
    lot = await _lot(db_session)
    await classify_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()))  # first attempt, no raise
    assert lot.stage == stages.CLASSIFIED and route.call_count == 2
    row = await _analysis(db_session, lot, "classify")
    assert row.result["status"] == "failed" and row.result["needs_check"] is True


async def test_classify_stage_without_llm_key_records_unknowns(db_session):
    lot = await _lot(db_session)
    await classify_stage(db_session, lot, Settings(_env_file=None, openrouter_api_key=""))
    assert lot.stage == stages.CLASSIFIED
    assert (await _analysis(db_session, lot, "classify")).result["status"] == "skipped"


DOC_ANSWER = {
    "payment_type": "unknown", "payment_days": None, "contract_format": "customer_template", "kp_only": None,
    "msp_only": None, "kp_validity_min_days": 60, "delivery_days": 10, "onsite_work": False, "training": False,
    "integration": False, "custom_development": False, "extra_requirements_over_5_pages": False, "risks": [],
    "evidence": [{"field": "kp_validity_min_days", "doc": 1, "quote": "не менее 60 календарных дней"}],
}


async def _classified(session, lot, **overrides):
    result = {**CLS, **overrides, "status": "ok"}
    session.add(Analysis(lot_id=lot.id, task="classify", result=result, prompt_version="classify_v1",
                         lot_hash=lot.content_hash))
    await session.flush()


@respx.mock
async def test_read_docs_stage_merges_gaps_from_documents(db_session):
    respx.post(OPENROUTER_URL).mock(return_value=ok(DOC_ANSWER))
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=[{"name": "Договор.docx", "url": "https://p.example/d"}])
    await _classified(db_session, lot)

    async def fetch(lot_row, settings):
        return [DocText(index=0, name="Договор.docx", url="https://p.example/d", kind="docx",
                        text="КП действует не менее 60 календарных дней. Поставка 10 рабочих дней.")]

    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch)
    assert lot.stage == stages.DOCS_READ
    row = await _analysis(db_session, lot, "read_docs")
    facts = row.result["facts"]
    assert facts["payment_days"] == 10  # from classify, kept
    assert facts["kp_validity_min_days"] == 60 and facts["contract_format"] == "customer_template"
    assert facts["tz_complexity"] == "simple"
    assert set(row.result["filled_from_docs"]) == {"kp_validity_min_days", "contract_format", "delivery_days"}
    assert row.result["docs"][0]["url"] == "https://p.example/d"
    ev = lot.evidence["kp_validity_min_days"]
    assert ev["source"] == "attachment" and ev["url"] == "https://p.example/d"


async def test_read_docs_stage_without_docs_passes_classification_through(db_session):
    lot = await _lot(db_session, stage=stages.CLASSIFIED)
    await _classified(db_session, lot)

    async def fetch(lot_row, settings):
        raise AssertionError("no docs: nothing to fetch")

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(OPENROUTER_URL)
        await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch)
    assert not route.called and lot.stage == stages.DOCS_READ
    row = await _analysis(db_session, lot, "read_docs")
    assert row.result["status"] == "no_docs" and row.result["facts"]["payment_days"] == 10
    assert row.result["facts"]["tz_complexity"] == "unknown"


async def test_read_docs_stage_unreadable_docs_advance(db_session):
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=[{"name": "скан.pdf", "url": "https://p.example/s"}])
    await _classified(db_session, lot)

    async def fetch(lot_row, settings):
        return [DocText(index=0, name="скан.pdf", url="https://p.example/s", kind="pdf", text="", error="no_text")]

    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch)
    row = await _analysis(db_session, lot, "read_docs")
    assert lot.stage == stages.DOCS_READ and row.result["status"] == "docs_unavailable"
    assert row.result["docs"][0]["error"] == "no_text"


async def _catalog(session):
    for i in range(3):
        session.add(CatalogSku(offer_id=f"OF-{i}", sku=f"KL-{i}", sku_norm=f"KL{i}", vendor="Kaspersky",
                               name=f"Kaspersky Endpoint Security вариант {i}", price=Decimal("1000.00")))
    await session.flush()


def _shortlist_fn(calls):
    async def shortlist(session, item_text, qty, vendor_hint=None, limit=20):
        calls.append((item_text, qty, vendor_hint, limit))
        if "Office" in item_text:
            return []
        return [{"offer_id": f"OF-{i}", "sku": f"KL-{i}", "name": f"Kaspersky Endpoint Security вариант {i}",
                 "vendor": "Kaspersky", "price": Decimal("1000.00"), "vat": Decimal("0.22"), "min_qty": 1,
                 "max_qty": 9999, "score": 0.8} for i in range(3)]
    return shortlist


@respx.mock
async def test_match_stage_writes_one_match_per_item_and_advances(db_session):
    respx.post(OPENROUTER_URL).mock(side_effect=[
        ok({"offer_id": "OF-1", "confidence": 0.95, "reason": "редакция и срок совпадают"}),
        ok({"offer_id": "OF-2", "confidence": 0.5, "reason": "?"}),
    ])
    lot = await _lot(db_session, stage=stages.DOCS_READ,
                     items=("KES Стандартный 1 год", "KES Расширенный 2 года", "MS Office 2021"))
    await _classified(db_session, lot)
    await _catalog(db_session)
    calls = []
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()),
                      shortlist=_shortlist_fn(calls), validate=_passes)
    assert lot.stage == stages.MATCHED
    assert calls[0] == ("KES Стандартный 1 год", Decimal("40.000"), "Kaspersky", 20)
    rows = (await db_session.execute(
        select(LotItem.position, Match).join(Match, Match.lot_item_id == LotItem.id)
        .where(LotItem.lot_id == lot.id).order_by(LotItem.position))).all()
    got = [(p, m.offer_id, m.sku, m.method, m.needs_check, m.confidence) for p, m in rows]
    assert got == [
        (0, "OF-1", "KL-1", "llm", False, Decimal("0.950")),
        (1, "OF-2", "KL-2", "llm", True, Decimal("0.500")),  # unsure: the manager checks, no second model
        (2, None, None, "trgm", True, Decimal("0.000")),
    ]
    assert rows[0][1].shortlist[0]["price"] == "1000.00"  # shortlist snapshot is JSON-safe

    # a rerun of the same lot version makes no new calls and keeps the matches, never duplicates
    with respx.mock(assert_all_called=False) as mock:
        again = mock.post(OPENROUTER_URL)
        lot.stage = stages.DOCS_READ
        await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()),
                          shortlist=_shortlist_fn([]), validate=_passes)
    assert not again.called
    # a new lot version is matched again and overwrites
    respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-0", "confidence": 0.99, "reason": "x"}))
    lot.content_hash = "n" * 64
    lot.stage = stages.DOCS_READ
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()),
                      shortlist=_shortlist_fn([]), validate=_passes)
    matches = (await db_session.execute(select(Match).join(LotItem, Match.lot_item_id == LotItem.id)
                                        .where(LotItem.lot_id == lot.id)
                                        .execution_options(populate_existing=True))).scalars().all()
    assert len(matches) == 3 and {m.offer_id for m in matches} == {"OF-0", None}


def _passes(item_text, qty, offer):
    return "pass", []


@respx.mock
async def test_match_stage_rejects_a_confident_pick_that_fails_the_catalog_check(db_session):
    respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-1", "confidence": 0.97, "reason": "похоже"}))
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=("KES Стандартный 1 год",))
    await _catalog(db_session)
    seen = []

    def band_fails(item_text, qty, offer):
        seen.append((item_text, qty, offer["offer_id"]))
        return "fail", ["40 мест не укладывается в диапазон 1-10"]

    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn([]),
                      validate=band_fails)
    match = (await db_session.execute(select(Match))).scalar_one()
    assert seen == [("KES Стандартный 1 год", Decimal("40.000"), "OF-1")]
    assert match.offer_id == "OF-1" and match.needs_check is True
    assert "не укладывается" in match.reason


@respx.mock
async def test_match_stage_without_the_catalog_validator_sends_picks_to_check(db_session):
    respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-1", "confidence": 0.97, "reason": "похоже"}))
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=("KES Стандартный 1 год",))
    await _catalog(db_session)
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn([]))
    match = (await db_session.execute(select(Match))).scalar_one()
    assert match.needs_check is True  # the default validator: catalog check absent or not passed


def test_default_validator_is_unknown_when_the_catalog_lane_is_absent(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_catalog(name, *args, **kwargs):
        if name.startswith("mprobot.catalog"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_catalog)
    verdict, reasons = default_validate_pick("KES 1 год", 40, {"offer_id": "OF-1"})
    assert verdict == "unknown" and reasons


@respx.mock
async def test_match_stage_caps_items_and_llm_requests_per_lot(db_session, monkeypatch):
    import mprobot.core.stage_llm as stage_llm

    monkeypatch.setattr(stage_llm, "MAX_MATCH_ITEMS", 3)
    monkeypatch.setattr(stage_llm, "MATCH_CALL_BUDGET", 2)
    route = respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-0", "confidence": 0.95, "reason": "x"}))
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=[f"KES позиция {i}" for i in range(5)])
    await _catalog(db_session)
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn([]),
                      validate=_passes)
    rows = (await db_session.execute(
        select(LotItem.position, Match).join(Match, Match.lot_item_id == LotItem.id)
        .where(LotItem.lot_id == lot.id).order_by(LotItem.position))).all()
    assert route.call_count == 2  # budget: items 0 and 1 only
    assert [(p, m.offer_id, m.needs_check) for p, m in rows] == [
        (0, "OF-0", False), (1, "OF-0", False), (2, None, True), (3, None, True), (4, None, True)]
    assert "лимит" in rows[2][1].reason and "много позиций" in rows[3][1].reason
    assert lot.stage == stages.MATCHED


_PG_TITLE = "Закупка неисключительных прав на использование программного обеспечения “СУБД Postgres Pro Standard”"
_GENERIC_LINE = "Услуги по предоставлению лицензий на право использовать компьютерное программное обеспечение"


@respx.mock
async def test_match_stage_matches_a_generic_line_by_the_lot_title(db_session):
    route = respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-1", "confidence": 0.95, "reason": "да"}))
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=(_GENERIC_LINE,))
    lot.title = _PG_TITLE
    await _catalog(db_session)
    calls, checked = [], []

    def passes(item_text, qty, offer):
        checked.append(item_text)
        return "pass", []

    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()),
                      shortlist=_shortlist_fn(calls), validate=passes)
    assert "Postgres Pro" in calls[0][0] and calls[0][1] == Decimal("40.000")  # qty stays the item's
    sent = route.calls[0].request.content.decode()
    assert "Postgres Pro" in sent and "lot_title" in sent  # the model sees the title
    assert "Postgres Pro" in checked[0]
    match = (await db_session.execute(select(Match))).scalar_one()
    assert match.offer_id == "OF-1" and match.needs_check is True  # the manager confirms a title-based pick
    assert "названию лота" in match.reason


@respx.mock
async def test_match_stage_keeps_a_specific_line_as_is(db_session):
    route = respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-1", "confidence": 0.95, "reason": "да"}))
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=("Лицензия на СУБД Postgres Pro Standard на 1 год",))
    lot.title = _PG_TITLE
    await _catalog(db_session)
    calls = []
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()),
                      shortlist=_shortlist_fn(calls), validate=_passes)
    assert calls[0][0] == "Лицензия на СУБД Postgres Pro Standard на 1 год"
    assert "lot_title" not in route.calls[0].request.content.decode()
    match = (await db_session.execute(select(Match))).scalar_one()
    assert match.needs_check is False and "названию лота" not in match.reason


def test_generic_line_rule():
    from mprobot.core.stage_llm import generic_item_line

    assert generic_item_line(_GENERIC_LINE, _PG_TITLE)
    assert generic_item_line("Поставка программного обеспечения", "Поставка лицензий Kaspersky Endpoint Security")
    assert not generic_item_line("KES Стандартный 1 год", "Лицензии Kaspersky")
    assert not generic_item_line("Лицензия Astra Linux", _PG_TITLE)
    # the title names no product either: nothing to gain
    assert not generic_item_line(_GENERIC_LINE, "Поставка лицензий на право использования программного обеспечения")
    assert not generic_item_line(_GENERIC_LINE, "")
    # a short product token keeps the line specific
    assert not generic_item_line("Лицензия на ПО 1С", "Поставка лицензий Kaspersky")
    assert not generic_item_line("Право использования Р7", "Поставка лицензий Kaspersky")
    assert generic_item_line("Лицензия на ПО на 1 год", "Поставка лицензий Kaspersky")
    assert generic_item_line("Программное обеспечение КТРУ: 58.29.32.000-00000002", "VR-тренажер «Криминалистика»")


@respx.mock
async def test_read_docs_stage_foreign_host_is_recorded_and_the_stage_completes(db_session, monkeypatch):
    from mprobot.sources import registry

    real = registry.load_descriptors()["fixture"]
    descriptor = dataclasses.replace(real, allowlist=frozenset({"p.example"}))
    monkeypatch.setattr(registry, "load_descriptors", lambda: {"fixture": descriptor})
    files = respx.get(url__regex=r".*").mock(return_value=httpx.Response(200, content=b"x"))
    lot = await _lot(db_session, stage=stages.CLASSIFIED,
                     docs=[{"name": "ТЗ.docx", "url": "https://files.elsewhere.example/tz.docx"}])
    await _classified(db_session, lot)
    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), doc_cache=DocTextCache())
    assert not files.called
    row = await _analysis(db_session, lot, "read_docs")
    assert lot.stage == stages.DOCS_READ and row.result["status"] == "docs_unavailable"
    assert row.result["docs"][0]["error"] == "off_allowlist"


async def test_read_docs_reads_only_the_current_lot_version(db_session):
    lot = await _lot(db_session, stage=stages.CLASSIFIED)
    db_session.add(Analysis(lot_id=lot.id, task="classify", result={**CLS, "status": "ok"},
                            prompt_version="classify_v1", lot_hash="o" * 64))  # an older version
    await db_session.flush()
    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), doc_cache=DocTextCache())
    facts = (await _analysis(db_session, lot, "read_docs")).result["facts"]
    assert facts["payment_days"] is None and facts["vendor"] is None  # old terms are not reused


@respx.mock
async def test_read_docs_stage_retry_reuses_extracted_texts(db_session):
    route = respx.post(OPENROUTER_URL).mock(side_effect=[_down(), _down(), ok(DOC_ANSWER)])
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=[{"name": "Договор.docx", "url": "https://p.example/d"}])
    await _classified(db_session, lot)
    fetched = []

    async def fetch(lot_row, settings):
        fetched.append(lot_row.id)
        return [DocText(index=0, name="Договор.docx", url="https://p.example/d", kind="docx",
                        text="КП действует не менее 60 календарных дней. Поставка 10 рабочих дней.")]

    cache = DocTextCache()
    with pytest.raises(StageRetry):
        await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch,
                              doc_cache=cache)
    lot.stage_attempts = 1
    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch,
                          doc_cache=cache)
    assert fetched == [lot.id] and route.call_count == 3
    assert lot.stage == stages.DOCS_READ
    assert cache.get(lot) is None  # dropped once the stage is done


@respx.mock
async def test_stages_with_default_chain_log_llm_calls_and_link_analysis(session_factory):
    respx.post(OPENROUTER_URL).mock(return_value=ok(CLS, model=SMALL))
    async with session_factory() as session, session.begin():
        lot = await _lot(session)
        lot_id = lot.id
    async with session_factory() as session, session.begin():
        lot = await session.get(Lot, lot_id)
        await classify_stage(session, lot, SETTINGS)
    async with session_factory() as session:
        calls = (await session.execute(select(LlmCall))).scalars().all()
        row = (await session.execute(select(Analysis))).scalar_one()
        lot = await session.get(Lot, lot_id)
    assert [(c.stage, c.task, c.lot_id, c.ok) for c in calls] == [("classify", "classify", lot_id, True)]
    assert row.llm_call_id == calls[0].id and lot.stage == stages.CLASSIFIED


def _retrying_factory(log, attempts=2):
    def make(role):
        chain = make_test_chain(log, primary=SMALL if role == "small" else BIG,
                                effort=None if role == "small" else "low")
        chain.attempts_per_model = attempts
        return chain
    return make


@respx.mock
async def test_match_budget_is_checked_before_every_request(db_session, monkeypatch):
    import mprobot.core.stage_llm as stage_llm

    monkeypatch.setattr(stage_llm, "MATCH_CALL_BUDGET", 2)
    route = respx.post(OPENROUTER_URL).mock(side_effect=[
        ok({"offer_id": "OF-0", "confidence": 0.5, "reason": "?"}),  # item 0: unsure, no second model
        ok({"offer_id": "OF-2", "confidence": 0.9, "reason": "ok"}),  # item 1
    ])
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=[f"KES позиция {i}" for i in range(3)])
    await _catalog(db_session)
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn([]),
                      validate=_passes)
    rows = (await db_session.execute(
        select(LotItem.position, Match).join(Match, Match.lot_item_id == LotItem.id)
        .where(LotItem.lot_id == lot.id).order_by(LotItem.position))).all()
    assert route.call_count == 2
    assert [(p, m.offer_id, m.needs_check) for p, m in rows] == [(0, "OF-0", True), (1, "OF-2", False),
                                                                (2, None, True)]
    assert "лимит" in rows[2][1].reason


@respx.mock
async def test_match_budget_stops_retries_inside_one_item(db_session, monkeypatch):
    import mprobot.core.stage_llm as stage_llm

    monkeypatch.setattr(stage_llm, "MATCH_CALL_BUDGET", 3)
    route = respx.post(OPENROUTER_URL).mock(side_effect=lambda request: _down())
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=("KES 1", "KES 2"))
    await _catalog(db_session)
    await match_stage(db_session, lot, SETTINGS, chain_factory=_retrying_factory(_Log()),
                      shortlist=_shortlist_fn([]), validate=_passes)
    assert route.call_count == 3  # 2 primary + 1 fallback attempt; the 4th request is never sent
    matches = (await db_session.execute(select(Match))).scalars().all()
    assert len(matches) == 2 and all(m.needs_check and m.offer_id is None for m in matches)
    assert all("лимит" in m.reason for m in matches)
    assert lot.stage == stages.MATCHED


@respx.mock
async def test_match_stage_outage_raises_stage_retry_until_the_last_attempt(db_session):
    respx.post(OPENROUTER_URL).mock(side_effect=lambda request: _down())
    lot = await _lot(db_session, stage=stages.DOCS_READ)
    await _catalog(db_session)
    with pytest.raises(StageRetry, match="match"):
        await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn([]),
                          validate=_passes)
    assert lot.stage == stages.DOCS_READ
    lot.stage_attempts = 2  # last attempt
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn([]),
                      validate=_passes)
    match = (await db_session.execute(select(Match))).scalar_one()
    assert lot.stage == stages.MATCHED and match.needs_check and match.offer_id is None


# ---------------------------------------------------------------- on-request offers and lots without items

PASSWORK_LINE = ("Право использования обновлений программы для электронных вычислительных машин «Менеджер паролей "
                 "Пассворк», редакция до 100 пользователей, расширенные функциональные возможности, гарантия на срок "
                 "2 (два) года")
NO_KEY = Settings(_env_file=None, openrouter_api_key="")


async def _on_request_catalog(session):
    session.add(CatalogSku(offer_id="https://store.example/passwork/passvork/", sku="ON-REQUEST-passvork",
                           sku_norm="ONREQUESTPASSVORK", vendor="Пассворк", vendor_slug="passwork", family="passvork",
                           name="Пассворк", price=None, on_request=True))
    session.add(CatalogSku(offer_id="OF-PRICED", sku="MGR-1", sku_norm="MGR1", vendor="Other", vendor_slug="other",
                           name="Менеджер задач для пользователей, редакция Стандарт", price=Decimal("500.00")))
    await session.flush()


async def test_match_stage_default_shortlist_offers_price_on_request_families(db_session):
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=(PASSWORK_LINE,))
    await _on_request_catalog(db_session)
    await match_stage(db_session, lot, NO_KEY)  # the real catalog shortlist, LLM off
    match = (await db_session.execute(select(Match))).scalar_one()
    offered = [c["offer_id"] for c in match.shortlist]
    assert "https://store.example/passwork/passvork/" in offered[:3], offered
    on_request = next(c for c in match.shortlist if c["sku"] == "ON-REQUEST-passvork")
    assert on_request["on_request"] is True and on_request["price"] is None
    assert match.needs_check is True and lot.stage == stages.MATCHED


async def _items_of(session, lot):
    return (await session.execute(select(LotItem).where(LotItem.lot_id == lot.id).order_by(LotItem.position)
                                  .execution_options(populate_existing=True))).scalars().all()


@respx.mock
async def test_software_lot_without_items_matches_its_title_as_one_line_to_check(db_session):
    route = respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "OF-1", "confidence": 0.95, "reason": "x"}))
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=())
    lot.title = "Закупка лицензий FastReport по потребности ПАО НЛМК"
    await _classified(db_session, lot, vendor="FastReport")
    await _catalog(db_session)
    calls = []
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn(calls),
                      validate=_passes)
    assert calls == [(lot.title, None, "FastReport", 20)]  # the title, quantity unknown
    items = await _items_of(db_session, lot)
    assert [(i.position, i.name, i.qty) for i in items] == [(0, lot.title, None)]
    match = (await db_session.execute(select(Match))).scalar_one()
    assert match.lot_item_id == items[0].id and match.offer_id == "OF-1"
    assert match.needs_check is True and "названи" in match.reason  # a derived line is always checked
    marker = (await _analysis(db_session, lot, "match")).result
    assert marker["derived_items"] == [{"lot_item_id": items[0].id, "source": "title"}]

    # a rerun of the same lot version neither duplicates the line nor asks the model again
    lot.stage = stages.DOCS_READ
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_shortlist_fn([]),
                      validate=_passes)
    assert route.call_count == 1 and len(await _items_of(db_session, lot)) == 1
    assert (await _analysis(db_session, lot, "match")).result["derived_items"] == marker["derived_items"]


async def test_non_software_lot_without_items_gets_no_derived_line(db_session):
    lot = await _lot(db_session, stage=stages.DOCS_READ, items=())
    await _classified(db_session, lot, is_software=False)
    calls = []
    await match_stage(db_session, lot, NO_KEY, shortlist=_shortlist_fn(calls))
    assert calls == [] and await _items_of(db_session, lot) == []
    assert lot.stage == stages.MATCHED


# ---------------------------------------------------------------- out-of-band quantity tier

_TIER_JURY = ("Kaspersky Security для интернет-шлюзов Russian Edition. 500-999 Node 1 year Renewal License, "
              "артикул KL4413RAUFR")
_TIER_BANDS = {"K": (10, 14), "S": (150, 249), "T": (250, 499)}


def _tier_offers():
    out = []
    for band, (lo, hi) in _TIER_BANDS.items():
        for suffix, term in (("FR", 12), ("DR", 24)):
            sku = f"KL4413RA{band}{suffix}"
            out.append({"offer_id": f"T-{sku}", "sku": sku, "family": "ksg", "vendor": "Kaspersky",
                        "name": f"Kaspersky Security для интернет-шлюзов. Продление лицензии: на {term // 12} год",
                        "price": Decimal("900.00"), "vat": None, "min_qty": lo, "max_qty": hi, "seats": None,
                        "term_months": term, "perpetual": False, "license_type": "renewal", "on_request": False,
                        "band_ok": False, "match": "trgm", "score": 0.7})
    return out


async def _tier_catalog(session):
    for o in _tier_offers():
        session.add(CatalogSku(offer_id=o["offer_id"], sku=o["sku"], sku_norm=o["sku"], vendor="Kaspersky",
                               name=o["name"], price=o["price"], min_qty=o["min_qty"], max_qty=o["max_qty"],
                               term_months=o["term_months"], license_type="renewal"))
    await session.flush()


def _tier_shortlist(session, item_text, qty, vendor_hint=None, limit=20):
    return _tier_offers()


async def test_match_stage_takes_the_nearest_band_for_an_article_outside_the_price_list(db_session):
    from mprobot.catalog.tier import is_tier_match

    lot = await _lot(db_session, stage=stages.DOCS_READ, items=(_TIER_JURY,))
    await _tier_catalog(db_session)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(OPENROUTER_URL)
        await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_tier_shortlist)
    assert not route.called  # deterministic: the model is not asked
    match = (await db_session.execute(select(Match))).scalar_one()
    assert (match.offer_id, match.method, match.needs_check) == ("T-KL4413RATFR", "article", False)
    assert match.confidence >= Decimal("0.8")
    assert "тир по количеству вне прайса - проверьте цену" in match.reason
    assert is_tier_match(match.offer_id, match.shortlist)
    assert not is_tier_match("T-KL4413RASFR", match.shortlist)


@respx.mock
async def test_match_stage_swaps_a_model_pick_that_misses_only_the_band(db_session):
    respx.post(OPENROUTER_URL).mock(return_value=ok({"offer_id": "T-KL4413RAKFR", "confidence": 0.95,
                                                     "reason": "продление на 1 год"}))
    lot = await _lot(db_session, stage=stages.DOCS_READ,
                     items=("Kaspersky Security для интернет-шлюзов, продление лицензии на 1 год, 750 узлов",))
    await _tier_catalog(db_session)
    await match_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), shortlist=_tier_shortlist)
    match = (await db_session.execute(select(Match))).scalar_one()
    assert (match.offer_id, match.needs_check) == ("T-KL4413RATFR", False)
    assert "тир по количеству вне прайса" in match.reason
