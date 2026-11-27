"""Review round of the wiring lane: publication safety, stale-base edits, auto dedup across history,
failure recording that never overwrites a newer state."""

import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from test_kp_stage import _deal, _seed_committed, _set, seed

import mprobot.kp.render as render
from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import KpFile, Lot, Quote
from mprobot.kp import stage as kp_stage
from mprobot.kp.pdf import PdfUnavailable
from mprobot.kp.quote import QuoteConflict, create_quote, current_quote, edit_prices

D = Decimal


@pytest.fixture(autouse=True)
def _no_soffice(monkeypatch):
    def no_pdf(*_a, **_k):
        raise PdfUnavailable("soffice not found")
    monkeypatch.setattr(render, "convert_to_pdf", no_pdf)


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, _env_file=None)


def _rev_dirs(settings):
    root = settings.data_dir / "kp"
    return sorted(p for p in root.glob("*/*") if p.is_dir()) if root.exists() else []


# ---------------------------------------------------------------- F2 publication

async def test_an_outer_rollback_after_issue_removes_the_published_directory(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory)
    with pytest.raises(RuntimeError):
        async with session_factory() as s, s.begin():
            q = await create_quote(s, deal_id, settings, source="auto")
            await render.issue_quote(s, q, settings)
            assert len(_rev_dirs(settings)) == 1
            raise RuntimeError("caller fails before commit")
    assert _rev_dirs(settings) == []


async def test_a_committed_issue_keeps_one_complete_directory(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory)
    async with session_factory() as s, s.begin():
        q = await create_quote(s, deal_id, settings, source="auto")
        await render.issue_quote(s, q, settings)
    [rev] = _rev_dirs(settings)
    async with session_factory() as s:
        [path] = (await s.execute(select(KpFile.path))).scalars().all()
    assert (settings.data_dir / path).parent == rev and rev.name.startswith("r1-")


async def test_a_savepoint_rollback_removes_the_directory_and_the_outer_transaction_goes_on(
        session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory)
    async with session_factory() as s, s.begin():
        q = await create_quote(s, deal_id, settings, source="auto")
        with pytest.raises(RuntimeError):
            async with s.begin_nested():
                await render.issue_quote(s, q, settings)
                raise RuntimeError("after publish")
        assert _rev_dirs(settings) == []
    async with session_factory() as s:
        assert (await s.execute(select(Quote.status))).scalar_one() == "draft"


async def test_a_released_savepoint_keeps_cleanup_armed_until_the_outer_rollback(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory)
    with pytest.raises(RuntimeError):
        async with session_factory() as s, s.begin():
            q = await create_quote(s, deal_id, settings, source="auto")
            async with s.begin_nested():  # released (committed) - the outer transaction is still open
                await render.issue_quote(s, q, settings)
            assert len(_rev_dirs(settings)) == 1
            raise RuntimeError("caller fails before the outer commit")
    assert _rev_dirs(settings) == []


async def test_a_released_savepoint_then_outer_commit_keeps_the_directory(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory)
    async with session_factory() as s, s.begin():
        q = await create_quote(s, deal_id, settings, source="auto")
        async with s.begin_nested():
            await render.issue_quote(s, q, settings)
    assert len(_rev_dirs(settings)) == 1
    async with session_factory() as s, s.begin():  # a later rollback on the same session factory changes nothing
        await s.rollback()
    assert len(_rev_dirs(settings)) == 1


async def test_closing_the_session_without_commit_removes_the_directory(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory)
    s = session_factory()
    q = await create_quote(s, deal_id, settings, source="auto")
    await render.issue_quote(s, q, settings)
    assert len(_rev_dirs(settings)) == 1
    await s.close()
    assert _rev_dirs(settings) == []


async def test_a_failure_while_recording_the_files_removes_the_directory(db_session, settings, monkeypatch):
    _lot, deal_id = await seed(db_session)
    q = await create_quote(db_session, deal_id, settings, source="auto")

    async def broken(*_a, **_k):
        raise OSError("read failed")
    monkeypatch.setattr(render, "_store", broken)
    with pytest.raises(OSError):
        await render.issue_quote(db_session, q, settings)
    assert _rev_dirs(settings) == []


def test_reconcile_removes_only_old_unreferenced_revision_directories(tmp_path):
    kp = tmp_path / "kp" / "7"
    kept, young, orphan, staging = kp / "r1-aaa", kp / "r2-bbb", kp / "r3-ccc", kp / ".staging-x"
    for d in (kept, young, orphan, staging):
        d.mkdir(parents=True)
        (d / "f.docx").write_bytes(b"x")
    old = time.time() - 3600
    for d in (kept, orphan, staging):
        os.utime(d, (old, old))
    removed = render.reconcile_orphans(tmp_path, {"kp/7/r1-aaa/f.docx"}, older_than_seconds=1800)
    assert sorted(removed) == sorted([orphan, staging])
    assert kept.exists() and young.exists()


async def test_the_worker_tick_reconciles_orphan_directories(session_factory, settings):
    from mprobot.worker import Worker

    orphan = settings.data_dir / "kp" / "1" / "r1-dead"
    orphan.mkdir(parents=True)
    old = time.time() - 7200
    os.utime(orphan, (old, old))
    await Worker(settings, session_factory, handlers={}, descriptors={}).run_scheduled()
    assert not orphan.exists()


# ---------------------------------------------------------------- F1 edits on an obsolete base

async def _issued_quote(session, settings):
    lot_id, deal_id = await seed(session)
    q = await create_quote(session, deal_id, settings, source="auto")
    await render.issue_quote(session, q, settings)
    return lot_id, deal_id, q


async def test_a_price_edit_on_a_stale_revision_is_a_conflict(db_session, settings):
    from mprobot.core.runner import mark_kp_stale

    lot_id, deal_id, q = await _issued_quote(db_session, settings)
    lot = await db_session.get(Lot, lot_id)
    lot.content_hash = "h2"
    await mark_kp_stale(db_session, lot_id)
    with pytest.raises(QuoteConflict, match="устарела"):
        await edit_prices(db_session, deal_id, {1: D("900")}, settings, base_revision=q.revision)
    assert (await current_quote(db_session, deal_id)).revision == 1


async def test_a_price_edit_on_a_revision_of_another_lot_version_is_a_conflict(db_session, settings):
    lot_id, deal_id, q = await _issued_quote(db_session, settings)
    (await db_session.get(Lot, lot_id)).content_hash = "h2"  # changed, not yet marked stale
    await db_session.flush()
    with pytest.raises(QuoteConflict):
        await edit_prices(db_session, deal_id, {1: D("900")}, settings, base_revision=q.revision)


async def test_after_a_fresh_build_the_edit_is_accepted(db_session, settings):
    lot_id, deal_id, q = await _issued_quote(db_session, settings)
    (await db_session.get(Lot, lot_id)).content_hash = "h2"
    await db_session.flush()
    fresh = await create_quote(db_session, deal_id, settings, source="manager")
    edited = await edit_prices(db_session, deal_id, {1: D("900")}, settings, base_revision=fresh.revision)
    assert (edited.revision, edited.lot_hash) == (3, "h2")


# ---------------------------------------------------------------- F6 auto dedup over the whole history

async def test_a_lot_changing_back_to_an_earlier_version_gets_no_second_auto_revision(db_session, settings):
    lot_id, deal_id = await seed(db_session)
    lot = await db_session.get(Lot, lot_id)
    for version in ("h1", "h2", "h1"):
        lot.content_hash, lot.stage = version, stages.SCORED
        await db_session.flush()
        await kp_stage.handle(db_session, lot, settings)
        assert lot.stage == stages.KP_READY
    quotes = (await db_session.execute(select(Quote).where(Quote.deal_id == deal_id))).scalars().all()
    assert sorted((q.revision, q.lot_hash, q.source) for q in quotes) == [(1, "h1", "auto"), (2, "h2", "auto")]


# ---------------------------------------------------------------- F5 failure recording rechecks the request

async def test_mark_failed_leaves_a_deal_that_moved_on_meanwhile(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY)
    await _set(session_factory, deal_id, kp_status="pending")
    seen = (await kp_stage._pending(session_factory, 10))[deal_id]
    async with session_factory() as s, s.begin():  # another builder succeeds in between
        q = await create_quote(s, deal_id, settings, source="manager")
        await render.issue_quote(s, q, settings)

    assert await kp_stage._mark_failed(session_factory, deal_id, "ошибка сборки: X", seen) == "ready"
    deal, [quote] = await _deal(session_factory, deal_id)
    assert deal.kp_status == "ready" and "ошибка сборки" not in (quote.note or "")


async def test_mark_failed_leaves_a_newer_request_pending(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY)
    await _set(session_factory, deal_id, kp_status="pending")
    seen = (await kp_stage._pending(session_factory, 10))[deal_id]
    await _set(session_factory, deal_id, updated_at=datetime.now(UTC) + timedelta(seconds=5))  # a new request

    assert await kp_stage._mark_failed(session_factory, deal_id, "ошибка сборки: X", seen) == "pending"


async def test_mark_failed_records_an_unchanged_request(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY)
    await _set(session_factory, deal_id, kp_status="pending")
    seen = (await kp_stage._pending(session_factory, 10))[deal_id]
    assert await kp_stage._mark_failed(session_factory, deal_id, "ошибка сборки: X", seen) == "failed"


async def test_a_create_failure_in_the_job_is_recorded(session_factory, settings, monkeypatch):
    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY)
    await _set(session_factory, deal_id, kp_status="pending")

    async def boom(*_a, **_k):
        raise RuntimeError("db hiccup")
    monkeypatch.setattr(kp_stage, "create_quote", boom)
    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "failed"}
    deal, _ = await _deal(session_factory, deal_id)
    assert deal.kp_status == "failed"
