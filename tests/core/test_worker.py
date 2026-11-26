from sqlalchemy import func, select, update

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Lot, Platform
from mprobot.worker import Worker


async def test_run_once_collects_enabled_platforms_and_runs_registered_steps(session_factory):
    seen = []

    async def prefilter(session, lot, settings):
        seen.append(lot.external_id)
        lot.stage = stages.PREFILTERED

    worker = Worker(Settings(_env_file=None), session_factory, handlers={"prefilter": prefilter})
    await worker.run_once()  # fixture platform is seeded disabled: nothing collected
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(Lot))).scalar_one() == 0
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).where(Platform.name == "fixture").values(enabled=True))
    await worker.run_once()
    assert sorted(seen) == ["FX-1001", "FX-1002", "FX-1003"]
    async with session_factory() as s:
        stages_now = (await s.execute(select(Lot.stage))).scalars().all()
    assert set(stages_now) == {stages.PREFILTERED}
    await worker.run_once()  # not due again, and nothing left in `collected`
    assert len(seen) == 3


async def test_step_failure_is_recorded_on_the_lot(session_factory):
    async def boom(session, lot, settings):
        raise RuntimeError("bad")

    worker = Worker(Settings(_env_file=None), session_factory, handlers={"prefilter": boom})
    await worker.seed_platforms()
    async with session_factory() as s, s.begin():
        await s.execute(update(Platform).where(Platform.name == "fixture").values(enabled=True))
    await worker.run_once()
    async with session_factory() as s:
        lot = (await s.execute(select(Lot).limit(1))).scalar_one()
    assert lot.stage == stages.COLLECTED and lot.stage_attempts == 1 and "bad" in lot.stage_error
