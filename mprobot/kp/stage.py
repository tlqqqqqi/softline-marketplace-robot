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
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.core import stages
from mprobot.db.models import Deal, Lot, Quote
from mprobot.kp.quote import QuoteError, create_quote, current_quote
from mprobot.kp.render import issue_quote

log = logging.getLogger(__name__)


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
