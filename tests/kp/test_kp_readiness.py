"""What a КП still needs (`kp_readiness`) and the progress of a requested build (`kp_progress`).

The checklist and the builder's refusal come from the same rules: a deal the checklist calls ready is
issued by the pending job, and one it calls not ready is refused with the checklist's own labels."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

import mprobot.kp.render as render
from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import CatalogSku, Deal, LotItem, Match
from mprobot.db.session import make_engine
from mprobot.kp import progress as kp_progress_mod
from mprobot.kp import stage as kp_stage
from mprobot.kp.pdf import PdfUnavailable
from mprobot.kp.quote import QuoteError, create_quote, edit_prices, quote_lines
from mprobot.kp.readiness import kp_notes, kp_readiness
from tests.conftest import URL
from tests.kp.test_kp_stage import _deal, _seed_committed, _set, seed

D = Decimal


@pytest.fixture(autouse=True)
def _no_soffice(monkeypatch):
    def no_pdf(*_a, **_k):
        raise PdfUnavailable("soffice not found")
    monkeypatch.setattr(render, "convert_to_pdf", no_pdf)


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, _env_file=None)


def _brief(missing):
    return [(m.position, m.field, m.label) for m in missing]


async def test_a_deal_with_every_value_known_is_ready(db_session):
    _lot, deal_id = await seed(db_session)
    assert await kp_readiness(db_session, deal_id) == []


async def test_a_catalog_offer_without_vat_asks_for_the_vat(db_session):
    _lot, deal_id = await seed(db_session, ext="V-1")
    await db_session.execute(update(CatalogSku).where(CatalogSku.offer_id == "o1V-1").values(vat=None))
    assert _brief(await kp_readiness(db_session, deal_id)) == [
        (0, "vat_mode", "Позиция 1: укажите НДС (22% / без НДС)")]


async def test_a_line_without_a_catalog_price_asks_for_a_price(db_session):
    _lot, deal_id = await seed(db_session, priced=False, ext="P-1")
    assert _brief(await kp_readiness(db_session, deal_id)) == [
        (0, "unit_price", "Позиция 1: нет цены каталога - укажите цену"),
        (1, "unit_price", "Позиция 2: нет цены каталога - укажите цену"),
    ]


async def test_a_line_without_qty_asks_for_the_qty(db_session):
    lot_id, deal_id = await seed(db_session, ext="Q-1")
    await db_session.execute(update(LotItem).where(LotItem.lot_id == lot_id, LotItem.position == 1).values(qty=None))
    assert _brief(await kp_readiness(db_session, deal_id)) == [(1, "qty", "Позиция 2: укажите количество")]


async def test_a_line_without_a_matched_offer_asks_for_a_price(db_session):
    lot_id, deal_id = await seed(db_session, ext="O-1")
    await db_session.execute(update(Match).where(Match.offer_id == "o2O-1").values(offer_id=None))
    assert _brief(await kp_readiness(db_session, deal_id)) == [  # a manager price is ex VAT: the rate too
        (1, "vat_mode", "Позиция 2: укажите НДС (22% / без НДС)"),
        (1, "offer", "Позиция 2: товар каталога не подобран - укажите цену")]


async def test_a_positive_vat_with_an_unknown_basis_asks_for_a_price_ex_vat(db_session):
    _lot, deal_id = await seed(db_session, ext="B-1")
    await db_session.execute(update(CatalogSku).where(CatalogSku.offer_id == "o2B-1")
                             .values(price_includes_vat=None))
    [(pos, field, label)] = _brief(await kp_readiness(db_session, deal_id))
    assert (pos, field) == (1, "unit_price") and "включён ли НДС" in label


async def test_a_passed_deadline_is_reported_without_a_position(db_session):
    _lot, deal_id = await seed(db_session, ext="D-1", deadline=datetime.now(UTC) - timedelta(hours=1))
    assert _brief(await kp_readiness(db_session, deal_id)) == [(None, "deadline", "Срок подачи КП истёк")]


async def test_items_of_a_current_draft_are_editable_and_follow_manager_edits(db_session, settings):
    _lot, deal_id = await seed(db_session, ext="E-1")
    await db_session.execute(update(CatalogSku).where(CatalogSku.offer_id == "o1E-1").values(vat=None))
    q1 = await create_quote(db_session, deal_id, settings, source="manager")
    [m] = await kp_readiness(db_session, deal_id)
    assert (m.field, m.editable) == ("vat_mode", True)

    await edit_prices(db_session, deal_id, {}, settings, base_revision=q1.revision, vats={0: D("0")})
    assert await kp_readiness(db_session, deal_id) == []


async def _tier_line(session, ext):
    """Seed a 5/5 deal whose first line was matched to the nearest quantity band (out-of-band tier)."""
    lot_id, deal_id = await seed(session, ext=ext)
    await session.execute(update(Match).where(Match.offer_id == "o1" + ext).values(
        shortlist=[{"offer_id": "o1" + ext, "sku": "KL1" + ext, "tier_out_of_band": True}]))
    return lot_id, deal_id


TIER_ASK = "Позиция 1: тир по количеству вне прайса - подтвердите цену"


async def test_an_out_of_band_tier_asks_the_manager_to_confirm_the_line_price(db_session, settings):
    _lot, deal_id = await _tier_line(db_session, "T-1")
    assert _brief(await kp_readiness(db_session, deal_id)) == [(0, "unit_price", TIER_ASK)]
    assert await kp_notes(db_session, deal_id) == []  # one place: the checklist, not a note
    with pytest.raises(QuoteError, match="тир по количеству вне прайса - подтвердите цену"):
        await create_quote(db_session, deal_id, settings, source="auto")  # no automatic КП at that price
    quote = await create_quote(db_session, deal_id, settings, source="manager")
    [line, _other] = await quote_lines(db_session, quote.id)
    assert line.catalog_price == D("3150.00") and quote.total_with_vat is not None
    [m] = await kp_readiness(db_session, deal_id)
    assert (m.position, m.field, m.label, m.editable) == (0, "unit_price", TIER_ASK, True)
    # the manager sets the price: confirmed, nothing is missing
    await edit_prices(db_session, deal_id, {0: D("3000.00")}, settings, base_revision=quote.revision)
    assert await kp_readiness(db_session, deal_id) == []


async def test_the_robot_leaves_a_tier_deal_for_the_manager_and_issues_it_once_the_price_is_set(
        db_session, settings):
    from mprobot.db.models import Lot, Quote

    lot_id, deal_id = await _tier_line(db_session, "T-3")
    lot = await db_session.get(Lot, lot_id)
    await kp_stage.handle(db_session, lot, settings)
    deal = await db_session.get(Deal, deal_id)
    assert lot.stage == stages.KP_READY and deal.kp_status != "ready"
    assert (await db_session.execute(select(Quote).where(Quote.deal_id == deal_id))).first() is None

    quote = await create_quote(db_session, deal_id, settings, source="manager")
    await edit_prices(db_session, deal_id, {0: D("3150.00")}, settings, base_revision=quote.revision)
    deal.kp_status = "pending"
    assert await kp_stage._build_one(db_session, deal_id, settings) == "ready"


async def test_an_auto_revision_with_a_tier_line_is_refused_at_issue(db_session, settings):
    """An auto draft built before the tier mark (or by an older robot) is not issued at that price."""
    _lot_id, deal_id = await seed(db_session, ext="T-4")
    quote = await create_quote(db_session, deal_id, settings, source="auto")
    await db_session.execute(update(Match).where(Match.offer_id == "o1T-4").values(
        shortlist=[{"offer_id": "o1T-4", "sku": "KL1T-4", "tier_out_of_band": True}]))
    with pytest.raises(QuoteError, match="тир по количеству вне прайса - подтвердите цену"):
        await render.issue_quote(db_session, quote, settings, pdf=False)


async def test_a_deal_without_tier_matches_has_no_notes(db_session):
    _lot, deal_id = await seed(db_session, ext="T-2")
    assert await kp_notes(db_session, deal_id) == []


async def test_without_a_draft_the_items_are_not_editable_yet(db_session):
    _lot, deal_id = await seed(db_session, ext="N-1")
    await db_session.execute(update(CatalogSku).where(CatalogSku.offer_id == "o1N-1").values(vat=None))
    [m] = await kp_readiness(db_session, deal_id)
    assert m.editable is False


# ---------------------------------------------------------------- builder uses the same checklist

async def test_the_pending_job_refuses_with_the_checklist_labels(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, stage=stages.KP_READY, ext="R-1")
    async with session_factory() as s, s.begin():
        await s.execute(update(CatalogSku).where(CatalogSku.offer_id == "o1R-1").values(vat=None))
    await _set(session_factory, deal_id, kp_status="pending")

    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "failed"}

    deal, [quote] = await _deal(session_factory, deal_id)
    assert quote.status == "draft" and "не выпущено: Позиция 1: укажите НДС (22% / без НДС)" in quote.note
    async with session_factory() as s:
        [m] = await kp_readiness(s, deal_id)
        assert m.editable is True  # the refused build left a draft to fill in


async def test_a_ready_checklist_means_the_job_issues_it(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY, ext="G-1")
    async with session_factory() as s:
        assert await kp_readiness(s, deal_id) == []
    await _set(session_factory, deal_id, kp_status="pending")
    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "ready"}


# ---------------------------------------------------------------- progress

async def test_a_requested_build_reports_its_real_steps(session_factory, settings, monkeypatch):
    _lot, deal_id = await _seed_committed(session_factory, met=3, stage=stages.KP_READY, ext="S-1")
    await _set(session_factory, deal_id, kp_status="pending", updated_at=datetime.now(UTC))

    async def now():
        async with session_factory() as s:
            deal = await s.get(Deal, deal_id)
            return await kp_progress_mod.kp_progress(s, deal)

    assert await now() == {"state": "queued", "pct": 5, "step": "в очереди"}

    seen = []
    real_render = render.render_docx

    def spy(doc, path):  # runs in a worker thread (asyncio.to_thread): its own loop and connection
        seen.append(asyncio.run(_peek(deal_id)))
        return real_render(doc, path)
    monkeypatch.setattr(render, "render_docx", spy)

    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "ready"}
    assert seen == [{"state": "building", "pct": 40, "step": "расчёт цены"}]
    assert await now() == {"state": "ready", "pct": 100, "step": "готово"}


async def _peek(deal_id):
    """The progress as the API sees it, from another connection, while the build transaction is open."""
    engine = make_engine(URL)
    try:
        async with AsyncSession(engine) as s:
            return await kp_progress_mod.kp_progress(s, await s.get(Deal, deal_id))
    finally:
        await engine.dispose()


async def test_a_refused_build_reports_failed(session_factory, settings):
    _lot, deal_id = await _seed_committed(session_factory, stage=stages.KP_READY, priced=False, ext="F-1")
    await _set(session_factory, deal_id, kp_status="pending")
    await kp_stage.build_pending(session_factory, settings)
    async with session_factory() as s:
        p = await kp_progress_mod.kp_progress(s, await s.get(Deal, deal_id))
    assert p["state"] == "failed" and p["pct"] < 100


async def test_no_progress_for_a_deal_never_requested(db_session):
    _lot, deal_id = await seed(db_session, ext="Z-1")
    assert await kp_progress_mod.kp_progress(db_session, await db_session.get(Deal, deal_id)) is None
