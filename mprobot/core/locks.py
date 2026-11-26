"""One row-lock order for a lot and its КП rows: Lot -> Deal -> Quote.

Every writer that touches deals or quotes of a lot (the collector marking a КП stale, quote revision
writers, КП issue) takes its locks through `lock_lot_chain`, so two transactions never hold rows the
other one needs. All locks are FOR NO KEY UPDATE: it serialises the writers but, unlike FOR UPDATE,
does not block FK inserts (KEY SHARE) from other transactions, e.g. `llm_calls` or `quote_lines`.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import Deal, Lot, Quote


@dataclass(frozen=True)
class LotChain:
    lot: Lot
    deals: list[Deal]
    quotes: list[Quote]


async def lock_lot_chain(
    session: AsyncSession, *, lot_id: int | None = None, deal_id: int | None = None,
) -> LotChain | None:
    """Lock the lot, then its deals, then their quotes (each set in id order) and reload them.

    Give `lot_id`, or `deal_id` to find the lot first (an unlocked read of the immutable `deals.lot_id`).
    None when the lot or the deal does not exist.
    """
    if (lot_id is None) == (deal_id is None):
        raise ValueError("lock_lot_chain takes exactly one of lot_id, deal_id")
    if deal_id is not None:
        lot_id = (await session.execute(select(Deal.lot_id).where(Deal.id == deal_id))).scalar_one_or_none()
        if lot_id is None:
            return None
    fresh = {"populate_existing": True}
    lot = (await session.execute(
        select(Lot).where(Lot.id == lot_id).with_for_update(key_share=True).execution_options(**fresh)
    )).scalar_one_or_none()
    if lot is None:
        return None
    deals = list((await session.execute(
        select(Deal).where(Deal.lot_id == lot_id).order_by(Deal.id)
        .with_for_update(key_share=True).execution_options(**fresh)
    )).scalars())
    quotes = list((await session.execute(
        select(Quote).where(Quote.deal_id.in_([d.id for d in deals])).order_by(Quote.id)
        .with_for_update(key_share=True).execution_options(**fresh)
    )).scalars()) if deals else []
    if deal_id is not None and deal_id not in {d.id for d in deals}:
        return None
    return LotChain(lot, deals, quotes)
