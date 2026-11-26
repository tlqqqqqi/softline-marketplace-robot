"""collect runner: idempotent upsert of lots and items, cursor in the same transaction, runs rows."""

import json
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select, text

from mprobot.core.models import SourcePage
from mprobot.core.runner import collect_platform
from mprobot.db.models import Deal, Lot, LotItem, Match, Platform, Quote, Run
from mprobot.sources.base import ParseDriftError, TransportError
from mprobot.sources.platforms.fixture import DEFAULT_PATH, DESCRIPTOR, FixtureSource


def _page_copy(tmp_path: Path, mutate) -> Path:
    data = json.loads(DEFAULT_PATH.read_text())
    mutate(data)
    path = tmp_path / "page.json"
    path.write_text(json.dumps(data, ensure_ascii=False))
    return path


async def _count(sf, model) -> int:
    async with sf() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


async def test_collect_twice_is_idempotent(session_factory):
    first = await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    assert (first.found, first.new, first.changed, first.errors, first.status) == (3, 3, 0, 0, "ok")
    second = await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    assert (second.found, second.new, second.changed) == (3, 0, 0)

    assert await _count(session_factory, Lot) == 3
    assert await _count(session_factory, LotItem) == 4
    async with session_factory() as s:
        runs = (await s.execute(select(Run).order_by(Run.id))).scalars().all()
        assert [(r.found, r.new, r.changed, r.status) for r in runs] == [(3, 3, 0, "ok"), (3, 0, 0, "ok")]
        assert all(r.duration_ms is not None and r.finished_at is not None for r in runs)
        platform = (await s.execute(select(Platform).where(Platform.name == "fixture"))).scalar_one()
        assert platform.cursor == {"page": 1} and platform.last_ok_at is not None
        assert platform.enabled is False  # the fixture platform is off by default
        lot = (await s.execute(select(Lot).where(Lot.external_id == "FX-1001"))).scalar_one()
        assert lot.stage == "collected" and lot.nmc == Decimal("184500.00")
        assert lot.evidence["nmc"]["quote"].startswith("НМЦ")
        assert lot.evidence["nmc"]["url"] == lot.url and lot.evidence["nmc"]["extractor"] == "fixture@v1"
        assert lot.kp_deadline.utcoffset().total_seconds() == 0


async def test_changed_lot_resets_stage_and_marks_quote_stale(session_factory, tmp_path):
    await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    async with session_factory() as s, s.begin():
        lot = (await s.execute(select(Lot).where(Lot.external_id == "FX-1002"))).scalar_one()
        lot.stage = "scored"
        deal = Deal(lot_id=lot.id, kp_status="ready", met=5)
        s.add(deal)
        await s.flush()
        s.add(Quote(deal_id=deal.id, revision=1, status="issued", lot_hash=lot.content_hash))
        old_hash = lot.content_hash

    def bump(data):
        data["lots"][1]["nmc"] = "99000"
        data["lots"][1]["items"].pop()  # one item withdrawn

    stats = await collect_platform(session_factory, FixtureSource(_page_copy(tmp_path, bump)), DESCRIPTOR)
    assert (stats.new, stats.changed) == (0, 1)
    async with session_factory() as s:
        lot = (await s.execute(select(Lot).where(Lot.external_id == "FX-1002"))).scalar_one()
        assert lot.stage == "collected" and lot.content_hash != old_hash and lot.changed_at is not None
        assert lot.nmc == Decimal("99000.00")
        items = (await s.execute(select(LotItem).where(LotItem.lot_id == lot.id))).scalars().all()
        assert [i.position for i in items] == [0]
        assert (await s.execute(select(Quote.status))).scalar_one() == "stale"
        assert (await s.execute(select(Deal.kp_status))).scalar_one() == "stale"
    assert await _count(session_factory, Lot) == 3


class _TwoPages(FixtureSource):
    """Page 1 parses, page 2 fails: page 1 and its cursor stay committed."""

    def __init__(self, fail):
        super().__init__()
        self.fail = fail

    async def iter_pages(self, cursor):
        async for page in super().iter_pages(cursor):
            yield page
        if isinstance(self.fail, TransportError):
            raise self.fail
        yield SourcePage(payload=b"broken", page_number=2, next_cursor={"page": 2})

    def parse(self, page):
        if page.payload == b"broken":
            raise self.fail
        return super().parse(page)


async def test_failure_after_a_good_page_keeps_it_and_its_cursor(session_factory):
    stats = await collect_platform(session_factory, _TwoPages(ParseDriftError("layout changed")), DESCRIPTOR)
    assert stats.status == "partial" and stats.new == 3 and stats.errors == 1
    stats = await collect_platform(session_factory, _TwoPages(TransportError("proxy down")), DESCRIPTOR)
    assert stats.status == "partial" and stats.new == 0
    async with session_factory() as s:
        platform = (await s.execute(select(Platform))).scalar_one()
        assert platform.cursor == {"page": 1}
        assert "proxy down" in platform.last_error
        run = (await s.execute(select(Run).order_by(Run.id.desc()).limit(1))).scalar_one()
        assert run.status == "partial" and "proxy down" in run.error
    assert await _count(session_factory, Lot) == 3


async def test_row_parse_errors_are_counted(session_factory, tmp_path):
    def break_one(data):
        data["lots"].append({"id": "FX-BAD"})  # no url/title -> row error, 1 of 4 is under the drift ratio

    stats = await collect_platform(session_factory, FixtureSource(_page_copy(tmp_path, break_one)), DESCRIPTOR)
    assert (stats.found, stats.new, stats.errors, stats.status) == (3, 3, 1, "partial")
    async with session_factory() as s:
        run = (await s.execute(select(Run))).scalar_one()
    assert run.status == "partial" and run.errors == 1
    assert run.error_rows[0]["page"] == 1 and "KeyError" in run.error_rows[0]["error"]


async def test_lots_of_other_platforms_are_untouched(session_factory):
    async with session_factory() as s, s.begin():
        await s.execute(text("INSERT INTO platforms (name, title, transport) VALUES ('other', 'O', 'direct')"))
        await s.execute(text(
            "INSERT INTO lots (platform, external_id, url, title, content_hash) "
            "VALUES ('other', 'FX-1001', 'https://o', 'o', 'h')"))
    stats = await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    assert stats.new == 3
    assert await _count(session_factory, Lot) == 4


async def _match_all(sf, external_id):
    async with sf() as s, s.begin():
        lot = (await s.execute(select(Lot).where(Lot.external_id == external_id))).scalar_one()
        items = (await s.execute(select(LotItem).where(LotItem.lot_id == lot.id))).scalars().all()
        for item in items:
            s.add(Match(lot_item_id=item.id, sku=f"SKU-{item.position}", confidence=Decimal("0.9"), method="llm"))


async def _matched_positions(sf, external_id):
    async with sf() as s:
        return sorted((await s.execute(
            select(LotItem.position).join(Match, Match.lot_item_id == LotItem.id).join(Lot, Lot.id == LotItem.lot_id)
            .where(Lot.external_id == external_id))).scalars().all())


async def test_changed_item_loses_its_match_unchanged_item_keeps_it(session_factory, tmp_path):
    await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    await _match_all(session_factory, "FX-1002")
    await _match_all(session_factory, "FX-1001")
    assert await _matched_positions(session_factory, "FX-1002") == [0, 1]

    def edit(data):
        data["lots"][1]["items"][1]["qty"] = "7"  # item 1 changed
        data["lots"][0]["nmc"] = "180000.00"  # FX-1001 changed, its only item did not

    stats = await collect_platform(session_factory, FixtureSource(_page_copy(tmp_path, edit)), DESCRIPTOR)
    assert stats.changed == 2
    assert await _matched_positions(session_factory, "FX-1002") == [0]
    assert await _matched_positions(session_factory, "FX-1001") == [0]

    def swap(data):
        data["lots"][1]["items"].reverse()  # items moved: both positions now hold another item

    await collect_platform(session_factory, FixtureSource(_page_copy(tmp_path, swap)), DESCRIPTOR)
    assert await _matched_positions(session_factory, "FX-1002") == []
