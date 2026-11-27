"""What a deal still needs before its КП can be issued: the deal page checklist.

`kp_readiness(session, deal_id)` lists the missing values, line by line, from the same rules the
builder refuses by (`quote.line_gaps`, the КП deadline, an excluded lot), on the lines the pending job
would build from: the latest revision when it was built from the current lot version (its lines are
what the manager edits, so `editable=True`), else the lot items with their catalog snapshot (the job
first builds a draft from them). The pending job (`kp.stage`) calls it before issuing and refuses with
these labels, so the checklist and the refusal cannot disagree.

A line matched to the nearest quantity band of the right offer (`catalog.tier`) is priced from a band the list does
not carry: the checklist asks to confirm that line's price (`unit_price`, editable on a draft) until the manager sets
one, and the automatic builder and issuer refuse with the same words (`quote.auto_line_problems`).

`kp_notes(session, deal_id)` lists information for the manager that never blocks the КП: a draft priced down to the
НМЦ (`quote.cap_to_nmc`) gets a deal-wide note «цена снижена до НМЦ».
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.tier import TIER_CONFIRM, tier_unconfirmed
from mprobot.core import stages
from mprobot.core.score import FLAG_NMC_CAPPED
from mprobot.db.models import Deal, Lot, Match, Quote
from mprobot.kp.quote import LineInput, current_quote, draft_input, item_lines, line_gaps, quote_lines
from mprobot.kp.render import kp_clock


@dataclass(frozen=True)
class Missing:
    position: int | None  # the line (0-based, shown as N + 1), None for the deal as a whole
    field: str  # qty | vat_mode | unit_price | offer | items | deadline | excluded | quote | deal | price_tier (note)
    label: str  # Russian, for the manager
    editable: bool = False  # the value can be filled in on the current draft's line


async def _pending_lines(session: AsyncSession, lot: Lot, deal_id: int) -> tuple[Quote | None, list[LineInput]]:
    """The current draft (None when the job would build one first) and the lines the job would build from."""
    latest = await current_quote(session, deal_id)
    draft = latest if (latest is not None and latest.lot_hash == lot.content_hash
                       and latest.status in ("draft", "issued")) else None
    if draft is not None:
        return draft, [draft_input(ln) for ln in await quote_lines(session, draft.id)]
    _rows, lines = await item_lines(session, lot.id)
    return None, lines


async def kp_readiness(session: AsyncSession, deal_id: int, *, now: datetime | None = None) -> list[Missing]:
    deal = await session.get(Deal, deal_id)
    if deal is None:
        return [Missing(None, "deal", "Сделка не найдена")]
    lot = await session.get(Lot, deal.lot_id)
    if lot.stage == stages.EXCLUDED:
        return [Missing(None, "excluded", f"Закупка исключена: {lot.excluded_reason or 'причина не указана'}")]
    draft, lines = await _pending_lines(session, lot, deal_id)
    editable = draft is not None
    matches = await _matches(session, lines)
    out = []
    for ln in lines:
        out.extend(Missing(ln.position, gap.field, f"Позиция {ln.position + 1}: {gap.ask}", editable)
                   for gap in line_gaps(ln))
        if tier_unconfirmed(matches.get(ln.lot_item_id), ln.offer_id, ln.override_price):
            out.append(Missing(ln.position, "unit_price", f"Позиция {ln.position + 1}: {TIER_CONFIRM}", editable))
    if not lines:
        out.append(Missing(None, "items", "В закупке нет позиций - КП не из чего собрать"))
    elif draft is not None and not out and draft.total_with_vat is None:
        out.append(Missing(None, "quote", "Черновик КП не рассчитан - сохраните цены позиций заново", True))
    if lot.kp_deadline is not None and lot.kp_deadline <= kp_clock(lot, now or datetime.now(UTC)):
        out.append(Missing(None, "deadline", "Срок подачи КП истёк"))
    return out


async def _matches(session: AsyncSession, lines: list[LineInput]) -> dict[int, Match]:
    ids = [ln.lot_item_id for ln in lines if ln.lot_item_id is not None]
    return {m.lot_item_id: m for m in (await session.execute(
        select(Match).where(Match.lot_item_id.in_(ids)))).scalars()} if ids else {}


async def kp_notes(session: AsyncSession, deal_id: int) -> list[Missing]:
    """Information that does not block the КП (the out-of-band tier is a price confirmation in the checklist)."""
    deal = await session.get(Deal, deal_id)
    if deal is None:
        return []
    lot = await session.get(Lot, deal.lot_id)
    draft, _lines = await _pending_lines(session, lot, deal_id)
    if draft is not None and FLAG_NMC_CAPPED in (draft.note or "").split("; "):
        return [Missing(None, "nmc_cap", "КП: цена снижена до НМЦ (цена каталога выше НМЦ)")]
    return []
