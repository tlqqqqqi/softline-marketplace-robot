"""When documents are read: the promising-lot gate, the manager's request, the immediate run."""

from datetime import UTC, datetime, timedelta

import pytest
import respx
from llm_helpers import ok
from sqlalchemy import select

from mprobot.core import docs_read, stages
from mprobot.core.docs_text import DocText
from mprobot.core.stage_llm import DocTextCache, read_docs_stage
from mprobot.db.models import Analysis, Lot
from mprobot.llm.providers import OPENROUTER_URL
from tests.core.test_stage_llm import DOC_ANSWER, SETTINGS, _analysis, _classified, _factory, _Log, _lot

HARD_OK = {"H1": "pass", "H2": "pass", "H3": "unknown", "H4": "pass", "H5": "pass"}


@pytest.mark.parametrize(("hard", "crit", "has_docs", "expected"), [
    (HARD_OK, {"C1": "pass", "C2": "unknown", "C3": "unknown", "C4": "pass", "C5": "unknown"}, True, True),
    (HARD_OK, {"C1": "fail", "C2": "unknown", "C3": "unknown", "C4": "pass", "C5": "unknown"}, True, True),
    (HARD_OK, {"C1": "fail", "C2": "fail", "C3": "unknown", "C4": "pass", "C5": "unknown"}, True, False),
    (HARD_OK, {"C1": "pass", "C2": "pass", "C3": "pass", "C4": "pass", "C5": "pass"}, False, False),
    ({**HARD_OK, "H2": "fail"}, {c: "unknown" for c in ("C1", "C2", "C3", "C4", "C5")}, True, False),
    ({}, {}, True, True),  # nothing known yet: everything still possible
])
def test_gate_rule(hard, crit, has_docs, expected):
    assert docs_read.is_promising(hard, crit, has_docs) is expected


DOCS = [{"name": "Договор.docx", "url": "https://p.example/d"}]


def _fetch_counter():
    calls = []

    async def fetch(lot_row, settings):
        calls.append(lot_row.id)
        return [DocText(index=0, name="Договор.docx", url="https://p.example/d", kind="docx",
                        text="КП действует не менее 60 календарных дней. Поставка 10 рабочих дней.")]

    return fetch, calls


async def test_unpromising_lot_is_skipped_without_download(db_session):
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=DOCS)
    # postpay 30 days (C1 fail) and the customer's contract (C2 fail): at most 3/5 even if the rest resolve
    await _classified(db_session, lot, payment_days=30, contract_format="customer_template")
    fetch, calls = _fetch_counter()
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(OPENROUTER_URL)
        await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch,
                              doc_cache=DocTextCache())
    assert calls == [] and not route.called
    assert lot.stage == stages.DOCS_READ
    row = await _analysis(db_session, lot, "read_docs")
    assert row.result["status"] == "skipped_not_promising"
    assert row.result["facts"]["payment_days"] == 30  # classify facts still flow on to score


async def test_hard_fail_lot_is_skipped(db_session):
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=DOCS)
    lot.kp_deadline = datetime.now(UTC) - timedelta(hours=1)  # H5 fail
    await _classified(db_session, lot)
    fetch, calls = _fetch_counter()
    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch,
                          doc_cache=DocTextCache())
    assert calls == []
    assert (await _analysis(db_session, lot, "read_docs")).result["status"] == "skipped_not_promising"


@respx.mock
async def test_manager_request_reads_an_unpromising_lot_and_is_finished(db_session):
    respx.post(OPENROUTER_URL).mock(return_value=ok(DOC_ANSWER))
    lot = await _lot(db_session, stage=stages.SCORED, docs=DOCS)
    await _classified(db_session, lot, payment_days=30, contract_format="customer_template")
    request, created = await docs_read.request_read(db_session, lot, by="jury")
    assert created and lot.stage == stages.CLASSIFIED  # sent back for the read and a re-score
    again, created_again = await docs_read.request_read(db_session, lot, by="jury")
    assert again.id == request.id and not created_again  # idempotent while queued

    fetch, calls = _fetch_counter()
    await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch,
                          doc_cache=DocTextCache())
    assert calls == [lot.id] and lot.stage == stages.DOCS_READ
    row = await _analysis(db_session, lot, "read_docs")
    assert row.result["status"] == "ok"
    assert row.result["quotes"] == [{"field": "kp_validity_min_days", "quote": "не менее 60 календарных дней",
                                     "doc_index": 0, "name": "Договор.docx", "url": "https://p.example/d"}]
    await db_session.refresh(request)
    assert request.result["status"] == "done" and request.result["read_status"] == "ok"
    assert request.result["started_at"] and request.result["finished_at"]
    # a new click after it finished queues a new read
    third, created_third = await docs_read.request_read(db_session, lot, by="jury")
    assert created_third and third.id != request.id


async def test_a_reread_never_resurrects_a_manually_dismissed_lot(db_session):
    lot = await _lot(db_session, stage=stages.SCORED, docs=DOCS)
    lot.raw = {**(lot.raw or {}), "manual_dismiss": {"by": "jury", "reason": "not ours"}}
    lot.excluded_reason = "убрано вручную"
    lot.stage = stages.EXCLUDED
    await db_session.flush()
    with pytest.raises(docs_read.ReadRefused):
        await docs_read.request_read(db_session, lot, by="jury")
    assert lot.stage == stages.EXCLUDED
    assert await docs_read.latest_request(db_session, lot.id) is None


async def test_a_stale_running_read_does_not_block_a_new_one(db_session):
    lot = await _lot(db_session, stage=stages.SCORED, docs=DOCS)
    long_ago = datetime.now(UTC) - docs_read.STALE_AFTER - timedelta(minutes=1)
    old, _ = await docs_read.request_read(db_session, lot, by="jury", now=long_ago)
    await docs_read.mark_running(db_session, old, now=long_ago)  # a run that crashed: its lease ran out
    new, created = await docs_read.request_read(db_session, lot, by="jury")
    assert created and new.id != old.id
    await db_session.refresh(old)
    assert old.result["status"] == "expired"


async def test_a_queued_request_waits_for_pickup_however_long_it_takes(db_session):
    lot = await _lot(db_session, stage=stages.SCORED, docs=DOCS)
    await _classified(db_session, lot, payment_days=30, contract_format="customer_template")  # not promising
    hours_ago = datetime.now(UTC) - timedelta(hours=2)
    request, _ = await docs_read.request_read(db_session, lot, by="jury", now=hours_ago)
    again, created = await docs_read.request_read(db_session, lot, by="jury")
    assert again.id == request.id and not created  # still queued: the same request, not a new one
    fetch, calls = _fetch_counter()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(OPENROUTER_URL).mock(return_value=ok(DOC_ANSWER))
        await read_docs_stage(db_session, lot, SETTINGS, chain_factory=_factory(_Log()), fetch_texts=fetch,
                              doc_cache=DocTextCache())
    assert calls == [lot.id]  # the late pickup still reads, the gate does not decide
    await db_session.flush()
    await db_session.refresh(request)
    assert request.result["status"] == "done"


async def test_a_retro_lot_is_gated_at_its_replay_clock(db_session):
    lot = await _lot(db_session, stage=stages.CLASSIFIED, docs=DOCS)
    lot.kp_deadline = datetime.now(UTC) - timedelta(days=30)  # long past now, two days ahead of the replay clock
    lot.raw = {"retro": True, "retro_clock": (lot.kp_deadline - timedelta(days=2)).isoformat()}
    await _classified(db_session, lot)
    assert await docs_read.lot_is_promising(db_session, lot, SETTINGS) is True
    lot.raw = {}
    assert await docs_read.lot_is_promising(db_session, lot, SETTINGS) is False  # a live lot: H5 fails now


async def test_collected_lot_keeps_its_stage_when_requested(db_session):
    lot = await _lot(db_session, stage=stages.COLLECTED, docs=DOCS)
    await docs_read.request_read(db_session, lot, by="jury")
    assert lot.stage == stages.COLLECTED  # the pipeline reaches read_docs on its own, the request waits


@respx.mock
async def test_run_requested_reads_queued_lots_at_once(session_factory):
    respx.post(OPENROUTER_URL).mock(return_value=ok(DOC_ANSWER))
    async with session_factory() as s, s.begin():
        lot = await _lot(s, stage=stages.SCORED, docs=DOCS)
        await _classified(s, lot, payment_days=30, contract_format="customer_template")
        await docs_read.request_read(s, lot, by="jury")
        lot_id = lot.id
    fetch, calls = _fetch_counter()

    async def handler(session, lot_row, settings):
        await read_docs_stage(session, lot_row, settings, chain_factory=_factory(_Log()), fetch_texts=fetch,
                              doc_cache=DocTextCache())

    done = await docs_read.run_requested(session_factory, SETTINGS, handler=handler)
    assert done == {lot_id: "ok"} and calls == [lot_id]
    async with session_factory() as s:
        lot = await s.get(Lot, lot_id)
        assert lot.stage == stages.DOCS_READ  # match + score run next in the worker
        req = (await s.execute(select(Analysis).where(Analysis.task == docs_read.REQUEST_TASK))).scalars().one()
        assert req.result["status"] == "done"
    assert await docs_read.run_requested(session_factory, SETTINGS, handler=handler) == {}
