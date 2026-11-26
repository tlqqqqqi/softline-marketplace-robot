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
revision of the current version just sets `ready`. Every failure ends as `kp_status="failed"` with the
reason in the revision's note; nothing here raises.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.core import stages
from mprobot.db.models import Deal, Lot, Quote
from mprobot.kp.quote import QuoteError, create_quote, current_quote, lock_deal
from mprobot.kp.render import _with_refusal, issue_quote

log = logging.getLogger(__name__)

PENDING_BATCH = 20


def _same_version(quote: Quote | None, lot: Lot) -> bool:
    return quote is not None and quote.lot_hash == lot.content_hash and quote.status in ("draft", "issued")


async def handle(session: AsyncSession, lot: Lot, settings) -> None:
    lot.stage = stages.KP_READY
    deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
    if deal is None or deal.met != 5:
        return
    latest = await current_quote(session, deal.id)
    if _same_version(latest, lot):
        if latest.status == "issued" or latest.source != "auto":
            return
        quote = latest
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


async def _pending_ids(session_factory: async_sessionmaker, limit: int) -> list[int]:
    async with session_factory() as session:
        return list((await session.execute(
            select(Deal.id).where(Deal.kp_status == "pending").order_by(Deal.updated_at, Deal.id).limit(limit)
        )).scalars())


async def _build_one(session: AsyncSession, deal_id: int, settings) -> str:
    deal, lot = await lock_deal(session, deal_id)
    if deal.kp_status != "pending":
        return deal.kp_status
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
    try:
        async with session.begin_nested():
            await issue_quote(session, quote, settings)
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
        ids = await _pending_ids(session_factory, limit)
    except Exception:  # noqa: BLE001
        log.exception("pending КП: listing failed")
        return out
    for deal_id in ids:
        try:
            async with session_factory() as session, session.begin():
                out[deal_id] = await _build_one(session, deal_id, settings)
        except Exception as exc:  # noqa: BLE001 - e.g. create_quote failed: record it in its own transaction
            log.exception("deal %s: pending КП failed", deal_id)
            out[deal_id] = await _mark_failed(session_factory, deal_id, f"ошибка сборки: {type(exc).__name__}")
    return out


async def _mark_failed(session_factory: async_sessionmaker, deal_id: int, reason: str) -> str:
    try:
        async with session_factory() as session, session.begin():
            deal, _lot = await lock_deal(session, deal_id)
            latest = await current_quote(session, deal_id)
            if latest is not None:
                latest.note = _with_refusal(latest.note, reason)
            deal.kp_status = "failed"
        return "failed"
    except Exception:  # noqa: BLE001
        log.exception("deal %s: could not mark the КП failed", deal_id)
        return "error"
