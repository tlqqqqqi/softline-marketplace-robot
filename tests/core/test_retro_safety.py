"""Retro replay safety: a live lot is never overwritten, a failed replay changes nothing, matches are re-decided,
and the КП of a retro lot is dated by the replay clock."""

import asyncio
from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx
from docx import Document
from llm_helpers import SMALL, ok
from sqlalchemy import func, select, text, update
from tenacity import wait_none
from test_retro import CLS, NEED, _catalog, _factory, _mock_card, _passes, _shortlist

from mprobot import retro
from mprobot.config import Settings
from mprobot.core.runner import ensure_platform
from mprobot.db.models import Deal, KpFile, Lot, LotItem, Match, Quote
from mprobot.llm.providers import OPENROUTER_URL
from mprobot.sources.platforms.utp_sbast import DESCRIPTOR, UtpSbastSource


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, openrouter_api_key="sk-test", data_dir=tmp_path)


async def _no_candidates(session, item_text, qty, vendor_hint=None, limit=20):
    return []


async def _broken(session, item_text, qty, vendor_hint=None, limit=20):
    raise RuntimeError("shortlist down")


async def _replay(sf, settings, *, shortlist=_shortlist, force=False):
    with respx.mock(assert_all_called=False) as router:
        _mock_card(router)
        router.post(OPENROUTER_URL).mock(side_effect=[
            ok(CLS, model=SMALL),
            ok({"offer_id": "OF-KSWG", "confidence": 0.95, "reason": "артикул KL4413RAUFR совпадает"}),
        ])
        async with httpx.AsyncClient() as client:
            source = UtpSbastSource(client, queries=("лицензии",), wait=wait_none())
            [result] = await retro.run_retro(sf, settings, source, ["43005583"], chain_factory=_factory,
                                             shortlist=shortlist, validate=_passes, fetch_texts=None, force=force)
    return result


async def _live_lot(sf) -> int:
    async with sf() as s, s.begin():
        await ensure_platform(s, DESCRIPTOR)
        lot = Lot(platform="utp_sbast", external_id=NEED, url="https://sberb2b.ru/needs/live", title="Живой лот",
                  content_hash="0" * 64, stage="scored", raw={"feed": "sberb2b"})
        s.add(lot)
        await s.flush()
        s.add(Deal(lot_id=lot.id, met=3, reason="живая сделка"))
        return lot.id


async def _snapshot(sf, lot_id):
    async with sf() as s:
        lot = await s.get(Lot, lot_id)
        deal = (await s.execute(select(Deal).where(Deal.lot_id == lot_id))).scalar_one_or_none()
        quotes = (await s.execute(select(Quote.revision, Quote.status).join(Deal).where(Deal.lot_id == lot_id)
                                  .order_by(Quote.revision))).all()
        items = (await s.execute(select(func.count()).select_from(LotItem).where(LotItem.lot_id == lot_id))).scalar()
        return (lot.title, lot.content_hash, lot.stage, dict(lot.raw or {}), deal and (deal.met, deal.reason),
                [tuple(q) for q in quotes], items)


async def test_a_live_lot_with_the_same_id_is_refused_and_left_alone(session_factory, settings):
    lot_id = await _live_lot(session_factory)
    before = await _snapshot(session_factory, lot_id)
    result = await _replay(session_factory, settings)
    assert result.error and "--force" in result.error and "не ретро" in result.error
    assert await _snapshot(session_factory, lot_id) == before


async def _waiting_on_a_lock(sf) -> None:
    async with sf() as s:
        for _ in range(200):
            waiting = await s.scalar(text(
                "select count(*) from pg_stat_activity where datname = current_database() "
                "and wait_event_type = 'Lock'"))
            if waiting:
                return
            await asyncio.sleep(0.05)
    raise AssertionError("the retro run never waited for the concurrent insert")


async def test_a_live_lot_collected_while_the_replay_claims_it_is_refused_not_marked_retro(session_factory, settings):
    async with session_factory() as s, s.begin():
        await ensure_platform(s, DESCRIPTOR)
    # the collector inserts the same need and has not committed yet when the replay claims it
    async with session_factory() as collector:
        await collector.begin()
        live = Lot(platform="utp_sbast", external_id=NEED, url="https://sberb2b.ru/needs/live", title="Живой лот",
                   content_hash="0" * 64, stage="scored", raw={"feed": "sberb2b"})
        collector.add(live)
        await collector.flush()
        lot_id = live.id
        replay = asyncio.create_task(_replay(session_factory, settings))
        await _waiting_on_a_lock(session_factory)
        await collector.commit()
    result = await replay
    assert result.error and "--force" in result.error and "не ретро" in result.error
    async with session_factory() as s:
        lot = await s.get(Lot, lot_id)
        assert (lot.title, lot.stage, lot.raw) == ("Живой лот", "scored", {"feed": "sberb2b"})
        assert (await s.scalar(select(func.count()).select_from(Lot).where(Lot.external_id == NEED))) == 1


async def test_the_replay_rechecks_the_live_condition_under_the_lot_lock(session_factory, settings):
    lot_id = await _live_lot(session_factory)
    before = await _snapshot(session_factory, lot_id)
    with pytest.raises(retro.RetroCollision):
        await retro._pipeline(session_factory, settings, lot_id, 1.0)
    assert await _snapshot(session_factory, lot_id) == before


async def test_force_replays_a_live_lot(session_factory, settings):
    await _catalog(session_factory)
    lot_id = await _live_lot(session_factory)
    result = await _replay(session_factory, settings, force=True)
    assert result.error is None and result.lot_id == lot_id and result.met == 5
    async with session_factory() as s:
        assert (await s.get(Lot, lot_id)).raw["retro"] is True


async def test_a_failed_forced_replay_leaves_the_live_lot_deal_and_quote_unchanged(session_factory, settings):
    lot_id = await _live_lot(session_factory)
    async with session_factory() as s, s.begin():
        deal = (await s.execute(select(Deal).where(Deal.lot_id == lot_id))).scalar_one()
        s.add(Quote(deal_id=deal.id, revision=1, status="issued", source="manager", lot_hash="0" * 64,
                    validity_days=30, valid_until=date(2026, 12, 31)))
    before = await _snapshot(session_factory, lot_id)
    result = await _replay(session_factory, settings, shortlist=_broken, force=True)
    assert result.error and "shortlist down" in result.error
    assert await _snapshot(session_factory, lot_id) == before


async def test_a_failed_rerun_of_a_retro_lot_leaves_it_as_it_was(session_factory, settings):
    await _catalog(session_factory)
    first = await _replay(session_factory, settings)
    assert first.error is None
    async with session_factory() as s, s.begin():  # an older card version: a rerun would rewrite it
        await s.execute(update(Lot).where(Lot.id == first.lot_id).values(title="СТАРОЕ", content_hash="x" * 64))
    before = await _snapshot(session_factory, first.lot_id)
    result = await _replay(session_factory, settings, shortlist=_broken)
    assert result.error and "shortlist down" in result.error
    assert await _snapshot(session_factory, first.lot_id) == before


async def test_a_replay_re_decides_a_stale_match(session_factory, settings):
    await _catalog(session_factory)
    first = await _replay(session_factory, settings, shortlist=_no_candidates)
    async with session_factory() as s:
        [m] = (await s.execute(select(Match).join(LotItem).where(LotItem.lot_id == first.lot_id))).scalars().all()
        assert m.offer_id is None and first.met != 5
    again = await _replay(session_factory, settings)  # same lot version, a better matcher
    async with session_factory() as s:
        [m] = (await s.execute(select(Match).join(LotItem).where(LotItem.lot_id == first.lot_id))).scalars().all()
    assert m.offer_id == "OF-KSWG" and again.met == 5, again.kp


async def test_the_kp_of_a_retro_lot_is_dated_by_the_replay_clock(session_factory, settings):
    await _catalog(session_factory)
    result = await _replay(session_factory, settings)
    assert "issued" in result.kp, result.kp
    async with session_factory() as s:
        quote = (await s.execute(select(Quote).join(Deal).where(Deal.lot_id == result.lot_id))).scalar_one()
        path = (await s.execute(select(KpFile.path).where(KpFile.quote_id == quote.id, KpFile.kind == "docx"))
                ).scalar_one()
    word = Document(str(settings.data_dir / path))
    cells = [p for t in word.tables for row in t.rows for c in row.cells for p in c.paragraphs]
    text = "\n".join(p.text for p in [*word.paragraphs, *cells])
    assert "от 12.10.2026" in text  # the replay clock (publication + 1 h, MSK), not today
    assert date.today().strftime("%d.%m.%Y") not in text
    assert quote.valid_until > date(2026, 10, 12) and quote.valid_until < date(2026, 12, 1)
    assert quote.total_with_vat == Decimal("450000.00")
