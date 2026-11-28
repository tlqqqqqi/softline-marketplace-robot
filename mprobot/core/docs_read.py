"""When lot documents are downloaded and read by the LLM: never for every lot.

1. Automatically, only for a PROMISING lot (`is_promising`): it has document links, no hard filter failed (a fail
   the manager waived on «вернуть в сделки» does not count),
   and the deal could still reach 4/5 if its unknown criteria resolved (met + unknown >= 4 among C1..C5,
   judged on the facts classify found, before any SKU match: C5 is unknown then). Any other lot gets a
   `read_docs` analysis with status `skipped_not_promising` (not an error) and goes on to match/score.
2. On demand: the manager's «Прочитать документы» (POST /api/deals/{id}/read-docs) writes a request row,
   `analyses(task="read_docs_request")`, result {"status": queued | running | done | expired,
   "requested_by", "requested_at", "started_at", "finished_at"}, and puts a lot that is past `classified`
   back to `classified` (attempts reset). The worker's read_docs step then reads it whatever the gate says,
   and match + score + kp run again as after any read (re-score). `run_requested` does the same read at
   once for queued requests, for the worker to call between platforms (as with requested КП).
   Idempotent: while a request is queued, or running within its `STALE_AFTER` lease, a new click returns it.

Documents are read in memory / a temp dir by `docs_text` and never kept; only facts and verified quotes are
stored (the `read_docs` analysis).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from mprobot.core import stages
from mprobot.core.clock import lot_clock
from mprobot.core.exclusion import DISMISS_KEY, waived_codes
from mprobot.core.score import (
    CRITERIA_CODES,
    FAIL,
    HARD_CODES,
    PASS,
    UNKNOWN,
    ItemMatch,
    LotView,
    criteria,
    hard_filters,
)
from mprobot.db.models import Analysis, Lot

log = logging.getLogger(__name__)

REQUEST_TASK = "read_docs_request"
REQUEST_VERSION = "read_docs_request_v1"
SKIPPED_NOT_PROMISING = "skipped_not_promising"
OPEN = ("queued", "running")
STALE_AFTER = timedelta(minutes=30)
MIN_POSSIBLE = 4  # met + unknown among C1..C5
# stages a requested read sends back to `classified` (the read_docs step runs on that stage)
_PAST_CLASSIFIED = (stages.DOCS_READ, stages.MATCHED, stages.SCORED, stages.KP_READY, stages.NOTIFIED,
                    stages.REVIEW, stages.EXCLUDED)


# ---------------------------------------------------------------- the gate

def is_promising(hard: Mapping[str, str], crit: Mapping[str, str], has_docs: bool,
                 waived: frozenset[str] = frozenset()) -> bool:
    """The one rule for an automatic read. `hard` / `crit`: code -> pass | fail | unknown. `waived`: hard checks a
    manager overrode («вернуть в сделки»); their fail does not block the read."""
    if not has_docs:
        return False
    if any(hard.get(code) == FAIL for code in HARD_CODES if code not in waived):
        return False
    possible = sum(1 for code in CRITERIA_CODES if crit.get(code, UNKNOWN) in (PASS, UNKNOWN))
    return possible >= MIN_POSSIBLE


async def lot_is_promising(session: AsyncSession, lot: Lot, settings: Any, now: datetime | None = None) -> bool:
    """`is_promising` on the lot as it stands at `classified`: classify facts, no SKU match yet."""
    from mprobot.core.rule_config import load_rule_config
    from mprobot.core.stage_rules import _facts, _items

    now = now or lot_clock(lot, datetime.now(UTC))  # a retro lot: H5 at its replay clock
    cfg = await load_rule_config(session, settings)
    items = await _items(session, lot)
    view = LotView.from_row(lot, items)
    facts = await _facts(session, lot)
    hard = hard_filters(view, facts, now, cfg)
    crit = criteria(view, facts, [ItemMatch(name=i.name, qty=i.qty, matched=False) for i in items], now, cfg)
    return is_promising({k: c.state for k, c in hard.items()}, {k: c.state for k, c in crit.items()},
                        bool(lot.docs), waived_codes(lot.raw))


# ---------------------------------------------------------------- requests

def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def is_open(row: Analysis | None, now: datetime | None = None) -> bool:
    """A queued request (open until the worker claims it, however long the queue is) or a running one whose
    lease (`STALE_AFTER` from its start) has not run out: a crashed run never blocks a new click."""
    status = (row.result or {}).get("status") if row is not None else None
    if status == "queued":
        return True
    if status != "running":
        return False
    since = _when(row.result.get("started_at")) or _when(row.result.get("requested_at")) or row.created_at
    return since is None or (now or datetime.now(UTC)) - since < STALE_AFTER


async def latest_request(session: AsyncSession, lot_id: int) -> Analysis | None:
    return (await session.execute(
        select(Analysis).where(Analysis.lot_id == lot_id, Analysis.task == REQUEST_TASK)
        .order_by(Analysis.id.desc()).limit(1))).scalars().first()


async def open_request(session: AsyncSession, lot_id: int, now: datetime | None = None) -> Analysis | None:
    row = await latest_request(session, lot_id)
    return row if is_open(row, now) else None


def _set(row: Analysis, **changes: Any) -> None:
    row.result = {**(row.result or {}), **changes}  # a new dict: JSONB change tracking


class ReadRefused(Exception):
    """The read may not be queued (the message is for the manager, HTTP 409)."""


async def request_read(session: AsyncSession, lot: Lot, *, by: str | None, now: datetime | None = None
                       ) -> tuple[Analysis, bool]:
    """Queue a read for `lot` (the caller holds the lot row lock and commits). (request, created).
    A lot the manager removed by hand stays removed: ReadRefused (only «Вернуть в сделки» brings it back)."""
    if lot.stage == stages.EXCLUDED and DISMISS_KEY in (lot.raw or {}):
        raise ReadRefused("сделка убрана в архив: сначала верните её в сделки")
    now = now or datetime.now(UTC)
    current = await latest_request(session, lot.id)
    if is_open(current, now):
        return current, False
    if current is not None and current.result.get("status") in OPEN:
        _set(current, status="expired", finished_at=_iso(now))
    row = Analysis(lot_id=lot.id, task=REQUEST_TASK, prompt_version=REQUEST_VERSION, lot_hash=lot.content_hash,
                   result={"status": "queued", "requested_by": by, "requested_at": _iso(now)})
    session.add(row)
    if lot.stage in _PAST_CLASSIFIED:
        lot.stage = stages.CLASSIFIED
        lot.stage_attempts = 0
        lot.stage_error = None
        lot.stage_updated_at = now
    await session.flush()
    return row, True


async def mark_running(session: AsyncSession, row: Analysis, now: datetime | None = None) -> None:
    """Show «running» while the read is under way: committed on its own connection, because the read runs
    inside the worker's lot transaction. A session bound to a bare connection (tests) just updates in place."""
    now = now or datetime.now(UTC)
    running = {**(row.result or {}), "status": "running", "started_at": _iso(now)}
    bind = session.bind
    if isinstance(bind, AsyncEngine):  # before the session touches the row, or the two would wait on each other
        async with bind.begin() as conn:
            await conn.execute(update(Analysis).where(Analysis.id == row.id).values(result=running))
    row.result = running


def finish_request(row: Analysis, read_status: str, now: datetime | None = None) -> None:
    _set(row, status="done", read_status=read_status, finished_at=_iso(now or datetime.now(UTC)))


async def run_requested(session_factory: async_sessionmaker, settings: Any, *, handler: Any = None,
                        limit: int = 5) -> dict[int, str]:
    """Read the documents of queued requests at once ({lot_id: read status}); never raises.

    For the worker to call between platforms. Takes lots at `classified` with an open request, one lot per
    transaction under the worker's lock (skip locked: a lot the worker holds is left to it)."""
    if handler is None:
        from mprobot.core.stage_llm import read_docs_stage as handler
    done: dict[int, str] = {}
    try:
        async with session_factory() as session:
            rows = (await session.execute(
                select(Analysis.lot_id).join(Lot, Lot.id == Analysis.lot_id)
                .where(Analysis.task == REQUEST_TASK, Analysis.result["status"].astext == "queued",
                       Lot.stage == stages.CLASSIFIED)
                .order_by(Analysis.id).limit(limit))).scalars().all()
    except Exception:  # noqa: BLE001
        log.exception("requested document reads: listing failed")
        return done
    for lot_id in dict.fromkeys(rows):
        try:
            async with session_factory() as session, session.begin():
                lot = (await session.execute(
                    select(Lot).where(Lot.id == lot_id, Lot.stage == stages.CLASSIFIED)
                    .with_for_update(skip_locked=True, key_share=True))).scalar_one_or_none()
                if lot is None:
                    continue
                await handler(session, lot, settings)
                lot.stage_error = None
                lot.stage_attempts = 0
                lot.stage_updated_at = datetime.now(UTC)
                row = await latest_request(session, lot_id)
                done[lot_id] = (row.result or {}).get("read_status", "") if row is not None else ""
        except Exception as exc:  # noqa: BLE001 - recorded on the lot like a worker step failure
            log.exception("requested document read failed for lot %s", lot_id)
            async with session_factory() as session, session.begin():
                await session.execute(update(Lot).where(Lot.id == lot_id).values(
                    stage_error=f"read_docs: {type(exc).__name__}: {exc}"[:2000],
                    stage_attempts=Lot.stage_attempts + 1))
    return done


async def set_lock_timeout(session: AsyncSession, seconds: int = 5) -> None:
    """A short row-lock wait for API writers (the worker may hold the lot during a long read)."""
    await session.execute(text(f"SET LOCAL lock_timeout = '{int(seconds)}s'"))


__all__ = ["OPEN", "REQUEST_TASK", "SKIPPED_NOT_PROMISING", "ReadRefused", "finish_request", "is_open", "is_promising",
           "latest_request", "lot_is_promising", "mark_running", "open_request", "request_read", "run_requested",
           "set_lock_timeout"]
