"""The `kp` worker step (scored -> kp_ready) and the job that builds КП the manager asked for.

`handle(session, lot, settings)`: the lot's deal gets an automatic КП only when it is 5/5 and every line
has a verified match and a full price (`create_quote(source="auto")` enforces it); then the revision is
issued (DOCX, PDF when LibreOffice is there). Anything short of that is left for the manager, no quote.
Idempotent per lot version: when the latest revision was built from the lot's current content hash, no
new revision is made (an auto draft left by an earlier refused issue is issued again; an issued or a
manager revision is left alone). A refused issue (deadline passed, lines changed) marks the deal
`kp_status="failed"`, the reason stays in `quotes.note`; the lot still moves on to `kp_ready`.

`build_pending(session_factory, settings)`: deals with `kp_status="pending"` (POST /api/deals/{id}/kp, a
manager price edit) are built and issued outside the stage order, one deal per transaction. The latest
draft of the current lot version is issued; with none, a manager revision is built first; an issued
revision of the current version just sets `ready`. Before issuing, the draft is checked with
`readiness.kp_readiness` (the deal page checklist) and refused with its labels when anything is missing.
Every failure ends as `kp_status="failed"` with the reason in the revision's note; nothing here raises.
Each step is reported to `progress.Reporter` for the deal page (queued 5 .. issued 100).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.core import stages
from mprobot.db.models import Deal, Lot, Quote
from mprobot.kp.progress import Reporter
from mprobot.kp.quote import QuoteError, create_quote, current_quote, lock_deal
from mprobot.kp.readiness import kp_readiness
from mprobot.kp.render import _with_refusal, issue_quote

log = logging.getLogger(__name__)

PENDING_BATCH = 20


def _same_version(quote: Quote | None, lot: Lot) -> bool:
    return quote is not None and quote.lot_hash == lot.content_hash and quote.status in ("draft", "issued")


async def _auto_built_for(session: AsyncSession, deal_id: int, lot_hash: str) -> bool:
    return (await session.execute(select(Quote.id).where(
        Quote.deal_id == deal_id, Quote.source == "auto", Quote.lot_hash == lot_hash).limit(1))).first() is not None


async def handle(session: AsyncSession, lot: Lot, settings) -> None:
    lot.stage = stages.KP_READY
    deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
    if deal is None or deal.met != 5:
        return
    await lock_deal(session, deal.id)  # Lot -> Deal -> Quote, before reading the revision history
    latest = await current_quote(session, deal.id)
    if _same_version(latest, lot):
        if latest.status == "issued" or latest.source != "auto":
            return
        quote = latest
    elif await _auto_built_for(session, deal.id, lot.content_hash):
        return  # this lot version already had its automatic КП (e.g. the lot changed A -> B -> A)
    else:
        try:
            quote = await create_quote(session, deal.id, settings, source="auto")
        except QuoteError as exc:
            log.info("lot %s: no automatic КП, left for the manager: %s", lot.id, exc)
            return
    try:
        await issue_quote(session, quote, settings)
    except QuoteError as exc:
        log.warning("lot %s: КП r%s not issued: %s", lot.id, quote.revision, exc)
        deal.kp_status = "failed"
        await session.flush()


@dataclass(frozen=True)
class Seen:
    """What a pending request looked like when the job picked it up: the deal's updated_at (bumped by
    every request and revision) and its latest revision."""
    updated_at: datetime | None
    revision: int | None


async def _pending(session_factory: async_sessionmaker, limit: int) -> dict[int, Seen]:
    async with session_factory() as session:
        latest = (select(func.max(Quote.revision)).where(Quote.deal_id == Deal.id)
                  .correlate(Deal).scalar_subquery())
        rows = (await session.execute(
            select(Deal.id, Deal.updated_at, latest).where(Deal.kp_status == "pending")
            .order_by(Deal.updated_at, Deal.id).limit(limit)
        )).all()
    return {r[0]: Seen(r[1], r[2]) for r in rows}


async def _build_one(session: AsyncSession, deal_id: int, settings, progress: Reporter | None = None) -> str:
    progress = progress or Reporter(None, deal_id)
    deal, lot = await lock_deal(session, deal_id)
    if deal.kp_status != "pending":
        return deal.kp_status
    progress.start(deal.updated_at)
    await progress.step("picking")
    latest = await current_quote(session, deal_id)
    if lot.stage == stages.EXCLUDED:
        if latest is not None:
            latest.note = _with_refusal(latest.note, f"закупка исключена: {lot.excluded_reason}")
        deal.kp_status = "failed"
        return "failed"
    if _same_version(latest, lot) and latest.status == "issued":
        deal.kp_status = "ready"
        return "ready"
    quote = latest if _same_version(latest, lot) else await create_quote(session, deal_id, settings,
                                                                          source="manager")
    missing = await kp_readiness(session, deal_id)  # the deal page checklist: one rule set for both
    if missing:
        reason = "; ".join(m.label for m in missing)
        quote.note = _with_refusal(quote.note, reason)
        deal.kp_status = "failed"
        log.info("deal %s: pending КП r%s refused: %s", deal_id, quote.revision, reason)
        return "failed"
    await progress.step("priced")
    try:
        async with session.begin_nested():
            await issue_quote(session, quote, settings, progress=progress.step)
    except Exception as exc:  # noqa: BLE001 - the deal is marked failed, the job goes on
        await session.refresh(quote)
        await session.refresh(deal)
        reason = str(exc) if isinstance(exc, QuoteError) else f"ошибка сборки: {type(exc).__name__}"
        quote.note = _with_refusal(quote.note, reason)
        deal.kp_status = "failed"
        log.warning("deal %s: pending КП r%s failed: %s", deal_id, quote.revision, reason)
        return "failed"
    return "ready"


async def build_pending(session_factory: async_sessionmaker, settings, *, limit: int = PENDING_BATCH) -> dict[int, str]:
    """Build and issue up to `limit` pending КП; returns {deal_id: resulting kp_status}. Never raises."""
    out: dict[int, str] = {}
    try:
        pending = await _pending(session_factory, limit)
    except Exception:  # noqa: BLE001
        log.exception("pending КП: listing failed")
        return out
    for deal_id, seen in pending.items():
        progress = Reporter(session_factory, deal_id)
        try:
            async with session_factory() as session, session.begin():
                out[deal_id] = await _build_one(session, deal_id, settings, progress)
        except Exception as exc:  # noqa: BLE001 - e.g. create_quote failed: record it in its own transaction
            log.exception("deal %s: pending КП failed", deal_id)
            out[deal_id] = await _mark_failed(session_factory, deal_id, f"ошибка сборки: {type(exc).__name__}", seen)
        await progress.finish(out[deal_id])  # after the commit: «ready» only once the files are there
    return out


async def _mark_failed(session_factory: async_sessionmaker, deal_id: int, reason: str, seen: Seen) -> str:
    """Record the failure only when the request is still the one the job picked up (under the lot-chain
    lock): a newer request, revision or successful build in between is left as it is."""
    try:
        async with session_factory() as session, session.begin():
            deal, _lot = await lock_deal(session, deal_id)
            latest = await current_quote(session, deal_id)
            now_seen = Seen(deal.updated_at, latest.revision if latest is not None else None)
            if deal.kp_status != "pending" or now_seen != seen:
                log.info("deal %s: КП request changed meanwhile, failure not recorded", deal_id)
                return deal.kp_status
            if latest is not None:
                latest.note = _with_refusal(latest.note, reason)
            deal.kp_status = "failed"
        return "failed"
    except Exception:  # noqa: BLE001
        log.exception("deal %s: could not mark the КП failed", deal_id)
        return "error"
