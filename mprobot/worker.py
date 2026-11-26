"""Worker: one process drives the pipeline by lot stage. Skeleton - stage logic comes from the lanes.

Loop: seed `platforms` from descriptors -> collect every enabled platform that is due ->
for each step in `stages.STEPS`, take lots whose stage equals `step.after` and call the
registered handler, one lot per transaction. A step without a handler is skipped (lots wait).

Handler contract: `async def handler(session, lot: db.models.Lot, settings) -> None`; it writes its
outputs and sets `lot.stage` (to `step.done`, `excluded` with a reason, or `review`) inside the
given transaction. A raise rolls the lot back; the worker then records stage_error/stage_attempts.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.config import Settings, get_settings
from mprobot.core import stages
from mprobot.core.runner import collect_platform, ensure_platform, record_failed_run
from mprobot.db.models import Lot, Platform
from mprobot.db.session import make_engine, make_session_factory
from mprobot.sources.base import SourceDescriptor, TransportConfigError
from mprobot.sources.http import build_client
from mprobot.sources.registry import load_descriptors

logger = logging.getLogger("mprobot.worker")

Handler = Callable[[AsyncSession, Lot, Settings], Awaitable[None]]
MAX_STAGE_ATTEMPTS = 3
BATCH = 50
TICK_SECONDS = 30.0


class Worker:
    def __init__(self, settings: Settings, session_factory: async_sessionmaker,
                 handlers: dict[str, Handler] | None = None,
                 descriptors: dict[str, SourceDescriptor] | None = None) -> None:
        self.settings = settings
        self.sf = session_factory
        self.handlers = dict(handlers or {})
        self.descriptors = dict(descriptors) if descriptors is not None else load_descriptors()

    async def seed_platforms(self) -> None:
        async with self.sf() as session, session.begin():
            for descriptor in self.descriptors.values():
                await ensure_platform(session, descriptor)

    async def collect_due(self) -> None:
        now = datetime.now(UTC)
        async with self.sf() as session:
            platforms = (await session.execute(select(Platform).where(Platform.enabled))).scalars().all()
        for platform in platforms:
            descriptor = self.descriptors.get(platform.name)
            if descriptor is None:
                continue
            if platform.last_run_at and now - platform.last_run_at < timedelta(minutes=descriptor.schedule_minutes):
                continue
            try:
                client = build_client(self.settings, descriptor)
            except TransportConfigError as exc:
                logger.error("collect %s: %s", descriptor.id, exc)
                await record_failed_run(self.sf, descriptor, f"TransportConfigError: {exc}")
                continue
            try:
                source = descriptor.factory(self.settings, client)
                await collect_platform(self.sf, source, descriptor)
            except Exception:  # noqa: BLE001 - one platform never stops the others; the run row has it
                logger.exception("collect %s failed", descriptor.id)
            finally:
                await client.aclose()

    async def run_step(self, step: stages.Step) -> int:
        handler = self.handlers.get(step.name)
        if handler is None:
            return 0
        async with self.sf() as session:
            ids = (await session.execute(
                select(Lot.id).where(Lot.stage == step.after, Lot.stage_attempts < MAX_STAGE_ATTEMPTS)
                .order_by(Lot.kp_deadline.asc().nulls_last(), Lot.id).limit(BATCH)
            )).scalars().all()
        done = 0
        for lot_id in ids:
            try:
                async with self.sf() as session, session.begin():
                    lot = (await session.execute(
                        select(Lot).where(Lot.id == lot_id, Lot.stage == step.after)
                        # NO KEY UPDATE: FK inserts from other transactions (DbCallLog -> llm_calls)
                        # take KEY SHARE on this row; FOR UPDATE would deadlock them against us
                        .with_for_update(skip_locked=True, key_share=True)
                    )).scalar_one_or_none()
                    if lot is None:
                        continue
                    await handler(session, lot, self.settings)
                    lot.stage_error = None
                    lot.stage_attempts = 0
                    lot.stage_updated_at = datetime.now(UTC)
                done += 1
            except Exception as exc:  # noqa: BLE001 - recorded on the lot, the loop goes on
                logger.exception("step %s failed for lot %s", step.name, lot_id)
                async with self.sf() as session, session.begin():
                    await session.execute(update(Lot).where(Lot.id == lot_id).values(
                        stage_error=f"{step.name}: {type(exc).__name__}: {exc}"[:2000],
                        stage_attempts=Lot.stage_attempts + 1,
                    ))
        return done

    async def run_once(self) -> None:
        await self.seed_platforms()
        await self.collect_due()
        for step in stages.STEPS:
            await self.run_step(step)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001
                logger.exception("worker tick failed")
            await asyncio.sleep(TICK_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    engine = make_engine(settings.database_url)
    asyncio.run(Worker(settings, make_session_factory(engine)).run_forever())


if __name__ == "__main__":
    main()
