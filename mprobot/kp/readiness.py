"""What a deal still needs before its КП can be issued: the deal page checklist.

`kp_readiness(session, deal_id)` lists the missing values, line by line, from the same rules the
builder refuses by (`quote.line_gaps`, the КП deadline, an excluded lot), on the lines the pending job
would build from: the latest revision when it was built from the current lot version (its lines are
what the manager edits, so `editable=True`), else the lot items with their catalog snapshot (the job
first builds a draft from them). The pending job (`kp.stage`) calls it before issuing and refuses with
these labels, so the checklist and the refusal cannot disagree.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.core import stages
from mprobot.db.models import Deal, Lot
from mprobot.kp.quote import current_quote, draft_input, item_lines, line_gaps, quote_lines
from mprobot.kp.render import kp_clock


@dataclass(frozen=True)
class Missing:
    position: int | None  # the line (0-based, shown as N + 1), None for the deal as a whole
    field: str  # qty | vat_mode | unit_price | offer | items | deadline | excluded | quote | deal
    label: str  # Russian, for the manager
    editable: bool = False  # the value can be filled in on the current draft's line


async def kp_readiness(session: AsyncSession, deal_id: int, *, now: datetime | None = None) -> list[Missing]:
    deal = await session.get(Deal, deal_id)
    if deal is None:
        return [Missing(None, "deal", "Сделка не найдена")]
    lot = await session.get(Lot, deal.lot_id)
    if lot.stage == stages.EXCLUDED:
        return [Missing(None, "excluded", f"Закупка исключена: {lot.excluded_reason or 'причина не указана'}")]
    latest = await current_quote(session, deal_id)
    draft = latest if (latest is not None and latest.lot_hash == lot.content_hash
                       and latest.status in ("draft", "issued")) else None
    if draft is not None:
        lines = [draft_input(ln) for ln in await quote_lines(session, draft.id)]
    else:
        _rows, lines = await item_lines(session, lot.id)
    editable = draft is not None
    out = [Missing(ln.position, gap.field, f"Позиция {ln.position + 1}: {gap.ask}", editable)
           for ln in lines for gap in line_gaps(ln)]
    if not lines:
        out.append(Missing(None, "items", "В закупке нет позиций - КП не из чего собрать"))
    elif draft is not None and not out and draft.total_with_vat is None:
        out.append(Missing(None, "quote", "Черновик КП не рассчитан - сохраните цены позиций заново", True))
    if lot.kp_deadline is not None and lot.kp_deadline <= kp_clock(lot, now or datetime.now(UTC)):
        out.append(Missing(None, "deadline", "Срок подачи КП истёк"))
    return out
