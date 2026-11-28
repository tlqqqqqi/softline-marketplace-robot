"""Worker: one process drives the pipeline by lot stage. Skeleton - stage logic comes from the lanes.

Loop: seed `platforms` from descriptors -> collect every enabled platform that is due ->
for each step in `stages.STEPS`, take lots whose stage equals `step.after` and call the
registered handler, one lot per transaction. A step without a handler is skipped (lots wait).

Handler contract: `async def handler(session, lot: db.models.Lot, settings) -> None`; it writes its
outputs and sets `lot.stage` (to `step.done`, `excluded` with a reason, or `review`) inside the
given transaction. A raise rolls the lot back; the worker then records stage_error/stage_attempts.

Wiring: `build_handlers()` imports each step's handler from `STAGE_HANDLER_PATHS` (`module:attribute`).
A lane module or attribute that does not exist yet logs a WARNING and its lots wait (dev); with
WORKER_STRICT_HANDLERS=1 that is fatal at start. A module that fails to import, or a handler that is not
`async` with 3 positional params, is always fatal. `PRE_STEP_HOOKS` put a script check in front of a
step's handler (the hard filters before match). `seed_platforms` also upserts the catalogue's inactive
platforms via `mprobot.sources.inactive.upsert_inactive` when that module exists.
Scheduled jobs run at the end of every tick: orphan КП directories (no kp_files row, older than 30 min)
are removed, pending КП builds (`kp.stage.build_pending`: API requests and
price edits), then the scheduled e-mail (`notify.cohort.run_mail`: the daily digest or the cohort mail).
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.config import Settings, get_settings
from mprobot.core import docs_read, stages
from mprobot.core.runner import collect_platform, ensure_platform, record_failed_run
from mprobot.db.models import Lot, Platform
from mprobot.db.session import make_engine, make_session_factory
from mprobot.kp import render as kp_render
from mprobot.kp import stage as kp_stage
from mprobot.notify import cohort, daily
from mprobot.notify import stage as notify_stage
from mprobot.sources.base import SourceDescriptor, TransportConfigError
from mprobot.sources.http import build_client
from mprobot.sources.registry import load_descriptors

logger = logging.getLogger("mprobot.worker")

Handler = Callable[[AsyncSession, Lot, Settings], Awaitable[None]]
MAX_STAGE_ATTEMPTS = 3
BATCH = 50
TICK_SECONDS = 30.0

# step name -> "module:attribute" of its handler (the real lane modules)
STAGE_HANDLER_PATHS: dict[str, str] = {
    "prefilter": "mprobot.core.stage_rules:prefilter_stage",
    "classify": "mprobot.core.stage_llm:classify_stage",
    "read_docs": "mprobot.core.stage_llm:read_docs_stage",
    "match": "mprobot.core.stage_llm:match_stage",
    "score": "mprobot.core.stage_rules:score_stage",
    "kp": "mprobot.kp.stage:handle",
    "notify": "mprobot.notify.stage:handle",
}
# step name -> a script check run in front of that step's handler, in the same transaction; when it moves
# the lot off `step.after` (e.g. excluded), the handler is skipped. The hard filters run again on the facts
# read from documents before SKU matching (no lot stage of their own: lots.stage has a DB CHECK).
PRE_STEP_HOOKS: dict[str, str] = {
    "match": "mprobot.core.stage_rules:hardfilter_stage",
}
STRICT_ENV = "WORKER_STRICT_HANDLERS"
INACTIVE_MODULE = "mprobot.sources.inactive"
QUIET_LOGGERS = ("httpx", "httpcore")
_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


def _is_missing(exc: ModuleNotFoundError, module: str) -> bool:
    """True when `module` itself (or a parent package) is absent, not one of its imports."""
    return exc.name is not None and (module == exc.name or module.startswith(exc.name + "."))


def _check_handler(step: str, target: str, fn: object) -> Handler:
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(f"step {step}: {target} is not an async function")
    try:
        inspect.signature(fn).bind(None, None, None)
    except TypeError:
        raise TypeError(f"step {step}: {target} must take (session, lot, settings) positionally") from None
    return fn  # type: ignore[return-value]


def chain_hook(hook: Handler, handler: Handler, target: str = "") -> Handler:
    """`hook` then `handler`, unless the hook moved the lot to another stage."""
    async def run(session: AsyncSession, lot: Lot, settings: Settings) -> None:
        before = lot.stage
        await hook(session, lot, settings)
        if lot.stage == before:
            await handler(session, lot, settings)

    run.__wrapped_hook__ = target  # type: ignore[attr-defined]
    return run


def build_handlers(paths: dict[str, str] | None = None, *, strict: bool | None = None) -> dict[str, Handler]:
    """Import every step's handler. A missing module or attribute is a WARNING and the step's lots wait (dev);
    with WORKER_STRICT_HANDLERS=1 it is fatal. A broken import or an invalid callable is always fatal."""
    if strict is None:
        strict = os.environ.get(STRICT_ENV, "").strip() == "1"
    handlers: dict[str, Handler] = {}
    for step, target in (STAGE_HANDLER_PATHS if paths is None else paths).items():
        module_name, _, attr = target.partition(":")
        attr = attr or "handle"
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if not _is_missing(exc, module_name):
                raise
            module = None
        if module is None or not hasattr(module, attr):
            what = f"module {module_name}" if module is None else f"{module_name} has no {attr}"
            if strict:
                raise RuntimeError(f"step {step}: {what} ({STRICT_ENV}=1)")
            logger.warning("step %s: %s not present yet, lots wait", step, what)
            continue
        handlers[step] = _check_handler(step, target, getattr(module, attr))
    for step, target in PRE_STEP_HOOKS.items():
        if step in handlers:
            module_name, _, attr = target.partition(":")
            hook = _check_handler(step, target, getattr(importlib.import_module(module_name), attr))
            handlers[step] = chain_hook(hook, handlers[step], target)
    return handlers


def redact(text: str, token: str = "") -> str:
    """Masks the exact configured token and any `bot<id>:<secret>` pattern."""
    if token:
        text = text.replace(token, "***")
    return _TOKEN_RE.sub("bot***", text)


class TokenRedactFilter(logging.Filter):
    """Masks Telegram bot tokens in the message, the traceback and the stack of every record passing a handler."""

    def __init__(self, token: str = "") -> None:
        super().__init__()
        self.token = token

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = redact(message, self.token)
        if clean != message:
            record.msg = clean
            record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self.token)
        if record.stack_info:
            record.stack_info = redact(record.stack_info, self.token)
        return True


def quiet_http_loggers() -> None:
    """httpx logs every request URL at INFO, and the Telegram URL carries the bot token."""
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def configure_logging(token: str = "") -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    quiet_http_loggers()
    for handler in logging.getLogger().handlers:
        handler.addFilter(TokenRedactFilter(token))


def _optional(module_name: str, attr: str):
    """`module.attr` when the (lane) module exists, else None."""
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if _is_missing(exc, module_name):
            return None
        raise
    return getattr(module, attr)


class Worker:
    def __init__(self, settings: Settings, session_factory: async_sessionmaker,
                 handlers: dict[str, Handler] | None = None,
                 descriptors: dict[str, SourceDescriptor] | None = None,
                 excel_builder: daily.ExcelBuilder | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.settings = settings
        self.excel_builder = excel_builder
        self.clock = clock or (lambda: datetime.now(UTC))
        self.sf = session_factory
        self.handlers = dict(handlers or {})
        self.descriptors = dict(descriptors) if descriptors is not None else load_descriptors()

    async def seed_platforms(self) -> None:
        async with self.sf() as session, session.begin():
            for descriptor in self.descriptors.values():
                await ensure_platform(session, descriptor)
            upsert_inactive = _optional(INACTIVE_MODULE, "upsert_inactive")
            if upsert_inactive is not None:
                result = upsert_inactive(session, skip_ids=self.descriptors.keys())
                if inspect.isawaitable(result):
                    await result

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
            except Exception as exc:  # noqa: BLE001 - a broken transport setup fails this platform only
                logger.exception("collect %s: client setup failed", descriptor.id)
                await record_failed_run(self.sf, descriptor, f"{type(exc).__name__}: {exc}")
                continue
            try:
                source = descriptor.factory(self.settings, client)
                await collect_platform(self.sf, source, descriptor)
            except Exception:  # noqa: BLE001 - one platform never stops the others; the run row has it
                logger.exception("collect %s failed", descriptor.id)
            finally:
                await client.aclose()
            await self.build_requested_kp()  # a long collection (17 platforms) must not hold a manager's КП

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
                        stage_error=redact(f"{step.name}: {type(exc).__name__}: {exc}",
                                           self.settings.telegram_bot_token.get_secret_value())[:2000],
                        stage_attempts=Lot.stage_attempts + 1,
                    ))
        return done

    async def run_once(self) -> None:
        await self.seed_platforms()
        await self.collect_due()
        for step in stages.STEPS:
            await self.run_step(step)
            await self.build_requested_kp()
        await self.run_scheduled()

    async def build_requested_kp(self) -> None:
        """Document reads and КП a manager asked for run between platforms and stages, not only at the end of a tick."""
        try:
            read = await docs_read.run_requested(self.sf, self.settings)
            if read:
                logger.info("requested document reads: %s", read)
        except Exception:  # noqa: BLE001 - a document read problem never stops the tick
            logger.exception("requested document reads failed")
        try:
            built = await kp_stage.build_pending(self.sf, self.settings)
            if built:
                logger.info("pending КП: %s", built)
        except Exception:  # noqa: BLE001 - a КП build problem never stops the tick
            logger.exception("pending КП job failed")

    async def run_scheduled(self) -> None:
        try:
            async with self.sf() as session:
                removed = await kp_render.reconcile_kp_files(session, self.settings)
            if removed:
                logger.info("removed %d orphan КП directories", len(removed))
        except Exception:  # noqa: BLE001
            logger.exception("КП file reconcile failed")
        try:
            built = await kp_stage.build_pending(self.sf, self.settings)
            if built:
                logger.info("pending КП: %s", built)
        except Exception:  # noqa: BLE001 - a КП build problem never stops the tick
            logger.exception("pending КП job failed")
        try:
            announced = await notify_stage.sweep(self.sf, self.settings, now=self.clock())
            if announced:
                logger.info("instant messages for review / late deals: %s", announced)
        except Exception:  # noqa: BLE001 - a delivery problem never stops the pipeline
            logger.exception("instant sweep failed")
        try:
            sent = await cohort.run_mail(self.sf, self.settings, now=self.clock(), excel_builder=self.excel_builder)
            if sent:
                logger.info("daily mail sent to %s", ", ".join(sent))
        except Exception:  # noqa: BLE001 - a delivery problem never stops the pipeline
            logger.exception("daily mail job failed")

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001
                logger.exception("worker tick failed")
            await asyncio.sleep(TICK_SECONDS)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.telegram_bot_token.get_secret_value())
    engine = make_engine(settings.database_url)
    asyncio.run(Worker(settings, make_session_factory(engine), handlers=build_handlers()).run_forever())


if __name__ == "__main__":
    main()
