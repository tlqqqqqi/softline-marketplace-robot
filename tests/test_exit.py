"""Wave 0 exit test: from an empty database migrated to head, collect the fixture page twice.

Expect 3 lots and their items exactly once; the second run reports 0 new / 0 changed.
Run end to end from a fresh worktree with scripts/exit_test.sh.
"""

from sqlalchemy import func, select, text

from mprobot.core.runner import collect_platform
from mprobot.db.models import Lot, LotItem, Run
from mprobot.sources.registry import load_descriptors


async def test_migrated_schema_has_pg_trgm(session_factory):
    async with session_factory() as s:
        assert (await s.execute(text("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'"))).scalar() == 1
        assert (await s.execute(text("SELECT version_num FROM alembic_version"))).scalar() is not None


async def test_collect_fixture_twice_without_duplicates(session_factory):
    descriptor = load_descriptors()["fixture"]
    source = descriptor.factory(None, None)
    first = await collect_platform(session_factory, source, descriptor)
    second = await collect_platform(session_factory, descriptor.factory(None, None), descriptor)
    assert (first.found, first.new, first.changed, first.status) == (3, 3, 0, "ok")
    assert (second.found, second.new, second.changed, second.status) == (3, 0, 0, "ok")
    async with session_factory() as s:
        lots = (await s.execute(select(func.count()).select_from(Lot))).scalar_one()
        items = (await s.execute(select(func.count()).select_from(LotItem))).scalar_one()
        distinct = (await s.execute(select(func.count(func.distinct(Lot.external_id))))).scalar_one()
        runs = (await s.execute(select(func.count()).select_from(Run))).scalar_one()
    assert (lots, distinct, items, runs) == (3, 3, 4, 2)
