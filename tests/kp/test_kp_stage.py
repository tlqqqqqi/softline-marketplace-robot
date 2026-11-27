"""kp stage (worker step `kp`, scored -> kp_ready) and the pending-КП job, on the test DB."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

import mprobot.kp.render as render
from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Analysis, CatalogSku, Deal, KpFile, Lot, LotItem, Match, Platform, Quote
from mprobot.kp import stage as kp_stage
from mprobot.kp.pdf import PdfUnavailable

D = Decimal


@pytest.fixture(autouse=True)
def _no_soffice(monkeypatch):
    def no_pdf(*_a, **_k):
        raise PdfUnavailable("soffice not found")
    monkeypatch.setattr(render, "convert_to_pdf", no_pdf)


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, _env_file=None)


async def seed(session, *, met=5, needs_check=False, stage=stages.SCORED, deadline=None, ext="ZK-15",
               priced=True) -> tuple[int, int]:
    if await session.scalar(select(Platform).where(Platform.name == "etpgpb")) is None:
        session.add(Platform(name="etpgpb", title="ЭТП ГПБ", transport="direct"))
        await session.flush()
    lot = Lot(platform="etpgpb", external_id=ext, url="https://x/15", title="Лицензии",
              customer_name="ООО «Ромашка»", content_hash="h1", stage=stage,
              excluded_reason="H1: не ПО" if stage == stages.EXCLUDED else None,
              kp_deadline=deadline or datetime.now(UTC) + timedelta(days=3))
    session.add(lot)
    await session.flush()
    items = [LotItem(lot_id=lot.id, position=0, name="Антивирус на 50 ПК", qty=D("50"), unit="лицензия"),
             LotItem(lot_id=lot.id, position=1, name="Сертификат", qty=D("2"), unit="шт")]
    session.add_all(items)
    offers = (("o1" + ext, "KL1", D("3150.00"), D("0")), ("o2" + ext, "CRT", D("1000.00"), D("0.22")))
    for offer, sku, price, vat in offers:
        session.add(CatalogSku(offer_id=offer, sku=sku + ext, sku_norm=sku + ext, name=f"Товар {sku}",
                               price=price if priced else None, vat=vat, price_includes_vat=False))
    await session.flush()
    for item, offer in zip(items, ("o1" + ext, "o2" + ext), strict=True):
        session.add(Match(lot_item_id=item.id, offer_id=offer, confidence=D("0.95"), method="article",
                          needs_check=needs_check and item.position == 1))
    session.add(Analysis(lot_id=lot.id, task="classify", prompt_version="v1", lot_hash="h1",
                         result={"payment_type": "postpay", "payment_days": 30}))
    deal = Deal(lot_id=lot.id, met=met)
    session.add(deal)
    await session.flush()
    return lot.id, deal.id


async def quotes_of(session, deal_id):
    rows = await session.execute(select(Quote).where(Quote.deal_id == deal_id).order_by(Quote.revision))
    return rows.scalars().all()


async def test_five_of_five_verified_deal_gets_an_issued_auto_quote(db_session, settings):
    lot_id, deal_id = await seed(db_session)
    lot = await db_session.get(Lot, lot_id)

    await kp_stage.handle(db_session, lot, settings)

    assert lot.stage == stages.KP_READY
    [quote] = await quotes_of(db_session, deal_id)
    assert (quote.source, quote.status, quote.lot_hash) == ("auto", "issued", "h1")
    deal = await db_session.get(Deal, deal_id)
    assert deal.kp_status == "ready"
    kinds = (await db_session.execute(select(KpFile.kind).where(KpFile.quote_id == quote.id))).scalars().all()
    assert kinds == ["docx"]
    assert (settings.data_dir / (await db_session.execute(
        select(KpFile.path).where(KpFile.quote_id == quote.id))).scalar_one()).exists()


async def test_rerun_on_the_same_lot_version_makes_no_new_revision(db_session, settings):
    lot_id, deal_id = await seed(db_session)
    lot = await db_session.get(Lot, lot_id)
    await kp_stage.handle(db_session, lot, settings)
    lot.stage = stages.SCORED
    await kp_stage.handle(db_session, lot, settings)

    assert len(await quotes_of(db_session, deal_id)) == 1
    assert lot.stage == stages.KP_READY


async def test_an_auto_draft_left_by_a_failed_issue_is_issued_not_duplicated(db_session, settings):
    from mprobot.kp.quote import create_quote

    lot_id, deal_id = await seed(db_session)
    await create_quote(db_session, deal_id, settings, source="auto")
    lot = await db_session.get(Lot, lot_id)
    await kp_stage.handle(db_session, lot, settings)

    [quote] = await quotes_of(db_session, deal_id)
    assert quote.status == "issued"


async def test_a_new_lot_version_gets_a_new_revision(db_session, settings):
    lot_id, deal_id = await seed(db_session)
    lot = await db_session.get(Lot, lot_id)
    await kp_stage.handle(db_session, lot, settings)
    lot.content_hash, lot.stage = "h2", stages.SCORED
    await db_session.flush()
    await kp_stage.handle(db_session, lot, settings)

    revs = await quotes_of(db_session, deal_id)
    assert [(q.revision, q.lot_hash, q.status) for q in revs] == [(1, "h1", "superseded"), (2, "h2", "issued")]


@pytest.mark.parametrize("kw", [{"met": 4}, {"needs_check": True}, {"priced": False}])
async def test_deals_short_of_auto_conditions_are_left_for_the_manager(db_session, settings, kw):
    lot_id, deal_id = await seed(db_session, **kw)
    lot = await db_session.get(Lot, lot_id)

    await kp_stage.handle(db_session, lot, settings)

    assert lot.stage == stages.KP_READY
    assert await quotes_of(db_session, deal_id) == []
    assert (await db_session.get(Deal, deal_id)).kp_status == "none"


async def test_a_lot_without_a_deal_moves_on(db_session, settings):
    lot_id, deal_id = await seed(db_session)
    await db_session.delete(await db_session.get(Deal, deal_id))
    await db_session.flush()
    lot = await db_session.get(Lot, lot_id)
    await kp_stage.handle(db_session, lot, settings)
    assert lot.stage == stages.KP_READY


async def test_a_refused_issue_marks_the_deal_failed_and_keeps_the_reason(db_session, settings):
    lot_id, deal_id = await seed(db_session, deadline=datetime.now(UTC) + timedelta(seconds=1))
    lot = await db_session.get(Lot, lot_id)
    lot.kp_deadline = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.flush()

    await kp_stage.handle(db_session, lot, settings)

    assert lot.stage == stages.KP_READY
    deal = await db_session.get(Deal, deal_id)
    assert deal.kp_status == "failed"
    [quote] = await quotes_of(db_session, deal_id)
    assert quote.status == "draft" and "срок подачи КП истёк" in quote.note
    assert (await db_session.execute(select(func.count()).select_from(KpFile))).scalar_one() == 0


def test_the_worker_wires_the_kp_step_to_this_handler():
    from mprobot.worker import build_handlers

    assert build_handlers()["kp"] is kp_stage.handle


# ---------------------------------------------------------------- pending КП job (W2)

async def _seed_committed(session_factory, **kw):
    async with session_factory() as s, s.begin():
        return await seed(s, **kw)


async def _deal(session_factory, deal_id):
    async with session_factory() as s:
        deal = await s.get(Deal, deal_id)
        return deal, list((await s.execute(
            select(Quote).where(Quote.deal_id == deal_id).order_by(Quote.revision))).scalars())


async def _set(session_factory, deal_id, **values):
    async with session_factory() as s, s.begin():
        deal = await s.get(Deal, deal_id)
        for k, v in values.items():
            setattr(deal, k, v)


async def test_a_requested_kp_without_any_quote_is_built_and_issued(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY)
    await _set(session_factory, deal_id, kp_status="pending")

    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "ready"}

    deal, [quote] = await _deal(session_factory, deal_id)
    assert deal.kp_status == "ready" and (quote.source, quote.status) == ("manager", "issued")
    assert await kp_stage.build_pending(session_factory, settings) == {}  # nothing pending any more


async def test_a_manager_price_edit_draft_is_issued_not_rebuilt(session_factory, settings):
    from mprobot.kp.quote import create_quote, edit_prices

    _lot, deal_id = await _seed_committed(session_factory, stage=stages.KP_READY)
    async with session_factory() as s, s.begin():
        q1 = await create_quote(s, deal_id, settings, source="auto")
        await edit_prices(s, deal_id, {1: D("900.00")}, settings, base_revision=q1.revision)

    await kp_stage.build_pending(session_factory, settings)

    deal, quotes = await _deal(session_factory, deal_id)
    assert [(q.revision, q.source, q.status) for q in quotes] == [(1, "auto", "superseded"), (2, "manager", "issued")]
    assert deal.kp_status == "ready"


async def test_an_unbuildable_pending_kp_fails_with_a_reason_and_the_job_goes_on(session_factory, settings):
    _l1, bad = await _seed_committed(session_factory, stage=stages.KP_READY, priced=False, ext="A-1")
    _l2, good = await _seed_committed(session_factory, met=4, stage=stages.KP_READY, ext="B-2")
    await _set(session_factory, bad, kp_status="pending")
    await _set(session_factory, good, kp_status="pending")

    assert await kp_stage.build_pending(session_factory, settings) == {bad: "failed", good: "ready"}

    deal, [quote] = await _deal(session_factory, bad)
    assert deal.kp_status == "failed" and quote.status == "draft" and "не выпущено" in quote.note


async def test_a_render_crash_is_recorded_as_failed(session_factory, settings, monkeypatch):
    _lot, deal_id = await _seed_committed(session_factory, stage=stages.KP_READY)
    await _set(session_factory, deal_id, kp_status="pending")

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(render, "render_docx", boom)

    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "failed"}
    deal, [quote] = await _deal(session_factory, deal_id)
    assert deal.kp_status == "failed" and "ошибка сборки: OSError" in quote.note


async def test_a_pending_kp_of_an_excluded_lot_fails(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, stage=stages.EXCLUDED)
    await _set(session_factory, deal_id, kp_status="pending")
    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "failed"}
    deal, quotes = await _deal(session_factory, deal_id)
    assert deal.kp_status == "failed" and quotes == []


async def test_the_worker_tick_builds_pending_kp_and_survives_a_job_crash(session_factory, settings, monkeypatch):
    from mprobot.worker import Worker

    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY)
    await _set(session_factory, deal_id, kp_status="pending")
    worker = Worker(settings, session_factory, handlers={}, descriptors={})
    await worker.run_scheduled()
    deal, _ = await _deal(session_factory, deal_id)
    assert deal.kp_status == "ready"

    async def crash(*_a, **_k):
        raise RuntimeError("boom")
    monkeypatch.setattr(kp_stage, "build_pending", crash)
    await worker.run_scheduled()  # logged, never raised
