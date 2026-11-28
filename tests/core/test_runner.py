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


async def test_a_clean_run_clears_the_previous_error(session_factory):
    await collect_platform(session_factory, _TwoPages(TransportError("proxy down")), DESCRIPTOR)
    stats = await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    assert stats.status == "ok"
    async with session_factory() as s:
        assert (await s.execute(select(Platform))).scalar_one().last_error is None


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


# ---------------------------------------------------------------- card enrichment (fetch_card)

from dataclasses import replace  # noqa: E402

from mprobot.sources.base import RateLimitError  # noqa: E402


class _CardSource(FixtureSource):
    supports_card = True

    def __init__(self, path=None, fail=(), rate_limit_on=None):
        super().__init__(path or DEFAULT_PATH)
        self.calls: list[str] = []
        self.fail = set(fail)
        self.rate_limit_on = rate_limit_on

    async def fetch_card(self, lot):
        self.calls.append(lot.external_id)
        if lot.external_id == self.rate_limit_on:
            raise RateLimitError("429")
        if lot.external_id in self.fail:
            raise TransportError("card timeout")
        return replace(lot, payment_text=f"Оплата по карточке {lot.external_id}")


async def _lots(sf):
    async with sf() as s:
        return {lot.external_id: lot for lot in (await s.execute(select(Lot))).scalars()}


async def test_cards_are_fetched_for_new_lots_only_and_politely(session_factory):
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    source = _CardSource()
    stats = await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0.7, sleep=sleep)
    assert stats.status == "ok" and sorted(source.calls) == ["FX-1001", "FX-1002", "FX-1003"]
    assert sleeps == [0.7, 0.7]  # a pause between card requests, none before the first
    lots = await _lots(session_factory)
    assert lots["FX-1001"].payment_text == "Оплата по карточке FX-1001"

    again = _CardSource()
    second = await collect_platform(session_factory, again, DESCRIPTOR, sleep=sleep)
    assert again.calls == [] and (second.new, second.changed) == (0, 0)  # unchanged listing: no card, no-op
    assert (await _lots(session_factory))["FX-1001"].payment_text == "Оплата по карточке FX-1001"


async def test_lots_whose_card_makes_no_request_get_no_pause(session_factory):
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    class OnlyOne(_CardSource):
        def card_needed(self, lot):
            return lot.external_id == "FX-1002"

    source = OnlyOne()
    stats = await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0.7, sleep=sleep)
    assert stats.status == "ok" and len(source.calls) == 3  # every lot still goes through fetch_card
    assert sleeps == []  # one real request: no pause before it, none for the others


async def test_a_changed_listing_refetches_that_card_only(session_factory, tmp_path):
    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)

    def bump(data):
        data["lots"][1]["nmc"] = "99000"

    source = _CardSource(_page_copy(tmp_path, bump))
    stats = await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
    assert source.calls == ["FX-1002"] and stats.changed == 1


async def test_a_failed_card_is_recorded_on_the_lot_and_retried_without_resetting_the_pipeline(session_factory):
    source = _CardSource(fail={"FX-1002"})
    stats = await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
    assert stats.status == "ok" and stats.new == 3  # the page is never failed by a card
    assert any(r.get("external_id") == "FX-1002" and "TransportError" in r["error"] for r in stats.error_rows)
    lot = (await _lots(session_factory))["FX-1002"]
    assert "TransportError" in lot.raw["card_error"] and lot.payment_text != "Оплата по карточке FX-1002"
    async with session_factory() as s, s.begin():
        row = await s.get(Lot, lot.id)
        row.stage = "classified"

    still = _CardSource(fail={"FX-1002"})
    again = await collect_platform(session_factory, still, DESCRIPTOR, card_delay=0)
    assert still.calls == ["FX-1002"] and again.changed == 0  # retried; still failing = no-op
    assert (await _lots(session_factory))["FX-1002"].stage == "classified"

    ok = _CardSource()
    third = await collect_platform(session_factory, ok, DESCRIPTOR, card_delay=0)
    assert ok.calls == ["FX-1002"] and third.changed == 1
    lot = (await _lots(session_factory))["FX-1002"]
    assert lot.payment_text == "Оплата по карточке FX-1002" and lot.stage == "collected"
    assert "card_error" not in lot.raw


async def test_a_rate_limit_stops_card_requests_for_the_rest_of_the_page(session_factory):
    source = _CardSource(rate_limit_on="FX-1001")
    stats = await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
    assert source.calls == ["FX-1001"] and stats.new == 3 and stats.status == "ok"
    lots = await _lots(session_factory)
    assert all("card_error" in lot.raw for lot in lots.values())


async def test_a_source_without_cards_is_never_asked(session_factory):
    class NoCard(_CardSource):
        supports_card = False

    source = NoCard()
    await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
    assert source.calls == []


async def _age_cards(sf, hours):
    from datetime import UTC, datetime, timedelta

    async with sf() as s, s.begin():
        for lot in (await s.execute(select(Lot))).scalars():
            lot.raw = {**lot.raw, "card_fetched_at": (datetime.now(UTC) - timedelta(hours=hours)).isoformat()}


async def test_the_card_fetch_time_is_stored(session_factory):
    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)
    lot = (await _lots(session_factory))["FX-1001"]
    assert lot.raw["card_fetched_at"] and lot.raw["listing_hash"]


async def test_old_cards_are_refetched_bounded_per_page_and_an_unchanged_card_is_a_noop(session_factory, monkeypatch):
    import mprobot.core.runner as runner

    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)
    await _age_cards(session_factory, 25)
    monkeypatch.setattr(runner, "CARD_REFRESH_PER_PAGE", 2)
    source = _CardSource()
    stats = await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
    assert len(source.calls) == 2 and stats.changed == 0  # same card content: no pipeline reset
    lots = await _lots(session_factory)
    fresh = [x for x in lots.values() if x.external_id in source.calls]
    from datetime import UTC, datetime, timedelta
    assert all(datetime.now(UTC) - datetime.fromisoformat(x.raw["card_fetched_at"]) < timedelta(minutes=5)
               for x in fresh)

    young = _CardSource()
    await _age_cards(session_factory, 1)
    await collect_platform(session_factory, young, DESCRIPTOR, card_delay=0)
    assert young.calls == []  # cards younger than 24 h are not re-read


async def test_a_card_only_change_updates_the_hash_and_resets_the_pipeline(session_factory):
    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)
    before = (await _lots(session_factory))["FX-1001"]
    async with session_factory() as s, s.begin():
        row = await s.get(Lot, before.id)
        row.stage = "scored"
    await _age_cards(session_factory, 30)

    class NewDeadlineOnCard(_CardSource):
        async def fetch_card(self, lot):
            card = await super().fetch_card(lot)
            return replace(card, payment_text="Оплата изменена в карточке") if lot.external_id == "FX-1001" else card

    stats = await collect_platform(session_factory, NewDeadlineOnCard(), DESCRIPTOR, card_delay=0)
    after = (await _lots(session_factory))["FX-1001"]
    assert stats.changed == 1 and after.content_hash != before.content_hash
    assert after.stage == "collected" and after.payment_text == "Оплата изменена в карточке"


async def test_failing_overdue_cards_rotate_to_the_back_of_the_refresh_budget(session_factory, monkeypatch):
    import mprobot.core.runner as runner

    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)
    await _age_cards(session_factory, 25)
    monkeypatch.setattr(runner, "CARD_REFRESH_PER_PAGE", 1)
    tried = []
    for _ in range(3):
        source = _CardSource(fail={"FX-1001", "FX-1002", "FX-1003"})
        await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
        tried += source.calls
    assert sorted(tried) == ["FX-1001", "FX-1002", "FX-1003"]  # each overdue card gets its turn
    lots = await _lots(session_factory)
    assert all(lot.raw.get("card_attempt_at") for lot in lots.values())


async def _overwrite_elsewhere(sf, external_id):
    """Another collector stores a fresh card for `external_id`: new fields and a new hash."""
    async with sf() as s, s.begin():
        row = (await s.execute(select(Lot).where(Lot.external_id == external_id))).scalar_one()
        row.payment_text = "Свежая карточка другого сборщика"
        row.content_hash = "fresh-hash"
        row.raw = {**row.raw, "fresh": True}


async def test_a_failed_refresh_keeps_fresh_fields_written_meanwhile(session_factory):
    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)
    await _age_cards(session_factory, 25)

    class Overlap(_CardSource):
        async def fetch_card(self, lot):
            if lot.external_id == "FX-1002":
                await _overwrite_elsewhere(session_factory, "FX-1002")
                raise TransportError("card timeout")
            return await super().fetch_card(lot)

    await collect_platform(session_factory, Overlap(), DESCRIPTOR, card_delay=0)
    lot = (await _lots(session_factory))["FX-1002"]
    assert lot.content_hash == "fresh-hash" and lot.payment_text == "Свежая карточка другого сборщика"
    assert lot.raw.get("fresh") and "TransportError" in lot.raw["card_error"]


async def test_a_skipped_refresh_keeps_fresh_fields_written_meanwhile(session_factory, tmp_path):
    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)

    def bump(data):
        data["lots"][0]["nmc"] = "99000"  # FX-1001 listing changed: its card is read; the others are young

    class Overlap(_CardSource):
        async def fetch_card(self, lot):
            if lot.external_id == "FX-1001":
                await _overwrite_elsewhere(session_factory, "FX-1002")
            return await super().fetch_card(lot)

    source = Overlap(_page_copy(tmp_path, bump))
    await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
    assert source.calls == ["FX-1001"]
    lot = (await _lots(session_factory))["FX-1002"]
    assert lot.content_hash == "fresh-hash" and lot.payment_text == "Свежая карточка другого сборщика"


async def test_a_duplicated_listing_row_is_fetched_once_and_does_not_eat_the_budget(
        session_factory, tmp_path, monkeypatch):
    import copy

    import mprobot.core.runner as runner

    await collect_platform(session_factory, _CardSource(), DESCRIPTOR, card_delay=0)
    await _age_cards(session_factory, 25)
    monkeypatch.setattr(runner, "CARD_REFRESH_PER_PAGE", 2)

    def dup(data):
        data["lots"].insert(1, copy.deepcopy(data["lots"][0]))  # FX-1001, FX-1001, FX-1002, FX-1003

    source = _CardSource(_page_copy(tmp_path, dup))
    await collect_platform(session_factory, source, DESCRIPTOR, card_delay=0)
    assert source.calls == ["FX-1001", "FX-1002"]


async def _add_title_line(sf, external_id):
    """What the match stage does for a lot without items: one line at position 0, matched."""
    async with sf() as s, s.begin():
        lot = (await s.execute(select(Lot).where(Lot.external_id == external_id))).scalar_one()
        item = LotItem(lot_id=lot.id, position=0, name=lot.title)
        s.add(item)
        await s.flush()
        s.add(Match(lot_item_id=item.id, sku="SKU-T", confidence=Decimal("0.9"), method="llm", needs_check=True))


async def _item_names(sf, external_id):
    async with sf() as s:
        return list((await s.execute(
            select(LotItem.name).join(Lot, Lot.id == LotItem.lot_id).where(Lot.external_id == external_id)
            .order_by(LotItem.position))).scalars().all())


async def test_a_line_derived_from_the_title_is_never_duplicated_by_a_recollect(session_factory, tmp_path):
    def no_items(data):
        data["lots"][0]["items"] = []

    page = _page_copy(tmp_path, no_items)
    await collect_platform(session_factory, FixtureSource(page), DESCRIPTOR)
    await _add_title_line(session_factory, "FX-1001")
    title = (await _item_names(session_factory, "FX-1001"))[0]

    # unchanged lot: a no-op, the derived line and its match stay
    await collect_platform(session_factory, FixtureSource(page), DESCRIPTOR)
    assert await _item_names(session_factory, "FX-1001") == [title]
    assert await _matched_positions(session_factory, "FX-1001") == [0]

    # changed lot, still no items: the line is dropped (the match stage derives it again)
    def changed(data):
        no_items(data)
        data["lots"][0]["nmc"] = "180000.00"

    await collect_platform(session_factory, FixtureSource(_page_copy(tmp_path, changed)), DESCRIPTOR)
    assert await _item_names(session_factory, "FX-1001") == []

    # the source starts naming items: they replace the derived line by position, its match goes
    await _add_title_line(session_factory, "FX-1001")
    await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    names = await _item_names(session_factory, "FX-1001")
    assert len(names) == 1 and names != [title]
    assert await _matched_positions(session_factory, "FX-1001") == []


async def test_a_platform_listed_inactive_is_enabled_once_its_plugin_exists(session_factory):
    from mprobot.core.runner import ensure_platform
    from mprobot.sources.inactive import INACTIVE_MARK

    async with session_factory() as session:
        session.add(Platform(name=DESCRIPTOR.id, title="old", transport="direct", enabled=False, cursor={},
                             last_error=f"{INACTIVE_MARK}нужен российский IP"))
        await session.flush()
        row = await ensure_platform(session, DESCRIPTOR)
        assert row.enabled is DESCRIPTOR.enabled_by_default and row.last_error is None


async def test_a_manually_disabled_platform_stays_disabled(session_factory):
    from mprobot.core.runner import ensure_platform

    async with session_factory() as session:
        session.add(Platform(name=DESCRIPTOR.id, title="old", transport="direct", enabled=False, cursor={},
                             last_error="TransportError: timeout"))
        await session.flush()
        row = await ensure_platform(session, DESCRIPTOR)
        assert row.enabled is False and row.last_error == "TransportError: timeout"


async def test_a_manager_restore_survives_a_changed_listing(session_factory, tmp_path):
    await collect_platform(session_factory, FixtureSource(), DESCRIPTOR)
    restore = {"by": "jury", "at": "2030-03-01T12:00:00+00:00", "reason": "закупка только для МСП", "codes": ["H4"]}
    async with session_factory() as s, s.begin():
        lot = (await s.execute(select(Lot).where(Lot.external_id == "FX-1002"))).scalar_one()
        lot.raw = {**(lot.raw or {}), "manual_restore": restore}

    def bump(data):
        data["lots"][1]["nmc"] = "99000"

    stats = await collect_platform(session_factory, FixtureSource(_page_copy(tmp_path, bump)), DESCRIPTOR)
    assert stats.changed == 1
    async with session_factory() as s:
        lot = (await s.execute(select(Lot).where(Lot.external_id == "FX-1002"))).scalar_one()
        assert lot.stage == "collected" and lot.raw["manual_restore"] == restore
