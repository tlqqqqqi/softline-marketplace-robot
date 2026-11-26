"""Worker stage handlers for the script rules: `prefilter` (collected -> prefiltered | excluded) and
`score` (matched -> scored | review | excluded). Signature per the worker contract:
`async def handler(session, lot, settings)`; `now` is injectable for tests.

score reads: lot + lot_items, matches + catalog_skus, analyses `classify` and `read_docs` made from
the lot's CURRENT content hash (older ones are ignored), rule settings. It writes:
- lots.hard_checks ({"H1": state, ..., "_why": {...}}) and lots.stage;
- deals (one per lot, upserted): criteria {"C1": {state, title, why, evidence?, flags?}, ...,
  "_margin": margin detail}, met, offer_ex_vat, cost_ex_vat, margin, headroom, priority, reason,
  review_required, lot_hash. A conclusive hard fail excludes the lot and drops its deal row.
Stage: review when a hard check is still unknown or C5 carries a flag (manual price, SKU check):
the deal is shown, but no automatic КП. Otherwise scored.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.core import stages
from mprobot.core.margin import Offer
from mprobot.core.prefilter import prefilter
from mprobot.core.rule_config import load_rule_config
from mprobot.core.score import Facts, ItemMatch, LotView, evaluate, hard_checks_json
from mprobot.db.models import Analysis, CatalogSku, Deal, Lot, Match
from mprobot.db.models import LotItem as LotItemRow


async def _items(session: AsyncSession, lot: Lot) -> list[LotItemRow]:
    return list((await session.execute(
        select(LotItemRow).where(LotItemRow.lot_id == lot.id).order_by(LotItemRow.position))).scalars())


async def prefilter_stage(session: AsyncSession, lot: Lot, settings, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    cfg = await load_rule_config(session, settings)
    result = prefilter(LotView.from_row(lot, await _items(session, lot)), now, cfg)
    lot.hard_checks = result.hard_checks
    if result.excluded:
        lot.excluded_reason = result.reason
        lot.stage = stages.EXCLUDED
    else:
        lot.excluded_reason = None
        lot.stage = stages.PREFILTERED


async def _facts(session: AsyncSession, lot: Lot) -> Facts:
    rows = (await session.execute(
        select(Analysis).where(Analysis.lot_id == lot.id, Analysis.task.in_(("classify", "read_docs")),
                               Analysis.lot_hash == lot.content_hash).order_by(Analysis.id.desc())
    )).scalars().all()
    latest: dict[str, dict] = {}
    for row in rows:
        latest.setdefault(row.task, row.result if isinstance(row.result, dict) else {})
    return Facts.from_analyses(latest.get("classify"), latest.get("read_docs"))


async def _matches(session: AsyncSession, items: list[LotItemRow]) -> list[ItemMatch]:
    ids = [i.id for i in items]
    matches = {m.lot_item_id: m for m in (await session.execute(
        select(Match).where(Match.lot_item_id.in_(ids)))).scalars()} if ids else {}
    offer_ids = {m.offer_id for m in matches.values() if m.offer_id}
    skus = {s.offer_id: s for s in (await session.execute(
        select(CatalogSku).where(CatalogSku.offer_id.in_(offer_ids)))).scalars()} if offer_ids else {}
    out = []
    for item in items:
        m = matches.get(item.id)
        sku = skus.get(m.offer_id) if m and m.offer_id else None
        offer = None if sku is None else Offer(
            offer_id=sku.offer_id, sku=sku.sku, vendor=sku.vendor, family=sku.family, price=sku.price, vat=sku.vat,
            price_includes_vat=sku.price_includes_vat, on_request=bool(sku.on_request))
        out.append(ItemMatch(
            name=item.name, qty=item.qty, matched=m is not None, offer=offer,
            confidence=Decimal(m.confidence) if m is not None else None,
            # a match pointing at an offer that is gone from the catalog needs a look
            needs_check=True if m is None else (bool(m.needs_check) or (m.offer_id is not None and sku is None)),
        ))
    return out


async def score_stage(session: AsyncSession, lot: Lot, settings, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    cfg = await load_rule_config(session, settings)
    items = await _items(session, lot)
    result = evaluate(LotView.from_row(lot, items), await _facts(session, lot), await _matches(session, items),
                      now, cfg)
    lot.hard_checks = hard_checks_json(result.hard)
    if result.excluded_reason:
        await session.execute(delete(Deal).where(Deal.lot_id == lot.id))
        lot.excluded_reason = result.excluded_reason
        lot.stage = stages.EXCLUDED
        return

    criteria = {code: check.to_json() for code, check in result.criteria.items()}
    criteria["_margin"] = result.margin.to_json()
    m = result.margin
    values = dict(
        criteria=criteria, met=result.met, offer_ex_vat=m.offer_ex_vat, cost_ex_vat=m.cost_ex_vat, margin=m.margin,
        headroom=m.headroom, priority=result.priority, reason=result.reason,
        review_required=result.review_required, lot_hash=lot.content_hash, updated_at=now,
    )
    deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
    if deal is None:
        session.add(Deal(lot_id=lot.id, **values))
    else:
        for key, value in values.items():
            setattr(deal, key, value)
    await session.flush()
    lot.excluded_reason = None
    lot.stage = stages.REVIEW if result.review_required else stages.SCORED
