"""Worker stage handlers for the script rules: `prefilter` (collected -> prefiltered | excluded) and
`score` (matched -> scored | review | excluded). Signature per the worker contract:
`async def handler(session, lot, settings)`; `now` is injectable for tests. Without it all three rule stages judge
at `core.clock.lot_clock` (a retro lot's replay clock, so a worker rerun of a restored retro lot or a requested
document reread is not excluded on today's H5), and stamp rows with wall time.

score reads: lot + lot_items, matches + catalog_skus, analyses `classify` and `read_docs` made from
the lot's CURRENT content hash (older ones are ignored), rule settings. It writes:
- lots.hard_checks ({"H1": state, ..., "_why": {...}}) and lots.stage;
- deals (one per lot, upserted): criteria {"C1": {state, title, why, evidence?, flags?}, ...,
  "_margin": margin detail}, met, offer_ex_vat, cost_ex_vat, margin, headroom, priority, reason,
  review_required, lot_hash. A conclusive hard fail excludes the lot (stage + excluded_reason) and
  KEEPS an existing deal row (its quotes and КП files hang off it by FK cascade): the deal is
  neutralised (met, priority None, review_required False, reason = the exclusion). No deal is
  created for a lot excluded before it had one. prefilter does the same when it excludes a lot that
  already has a deal. Readers list deals only where lots.stage != 'excluded'.
- vendor-level VAT for offers without VAT: from the catalog rows of the matched vendors
  (`margin.vendor_vat_from_rows`), still flagged as inferred.
hardfilter (docs_read, before match; run by the worker in front of the match handler): H1-H5 again with the
facts classify and read_docs found (kp_only, msp_only, is_software, ...); a conclusive fail excludes the lot
before any SKU matching is paid for; otherwise it writes lots.hard_checks and leaves the stage as is.
Card facts: `lots.raw["card_facts"]` (terms a plugin parsed by script from a structured card, e.g. СберB2B payment
and interaction) win over the LLM facts where they are known; unknown card facts leave the LLM's value.
Manager override: `lots.raw["manual_restore"]` = {by, at, reason, codes} (`exclusion.restore_lot`) waives the
listed hard checks in all three handlers: their fail stays in hard_checks (`_manual`) but does not exclude, and the
lot goes to review. A fail on a check the manager did not waive still excludes.
Stage: review when a hard check is still unknown or C5 carries a flag (manual price, SKU check):
the deal is shown, but no automatic КП. Otherwise scored. The out-of-band tier flag (`catalog.tier`: the nearest
quantity band of the right offer) is information only: C5 passes, it shows the flag, the stage stays scored.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.tier import is_tier_match
from mprobot.core import stages
from mprobot.core.clock import lot_clock
from mprobot.core.exclusion import dismissed_reason, waived_codes
from mprobot.core.margin import Offer, vendor_vat_from_rows
from mprobot.core.prefilter import prefilter
from mprobot.core.rule_config import load_rule_config
from mprobot.core.score import FAIL, HARD_CODES, Facts, ItemMatch, LotView, evaluate, hard_checks_json, hard_filters
from mprobot.db.models import Analysis, CatalogSku, Deal, Lot, Match
from mprobot.db.models import LotItem as LotItemRow


async def _items(session: AsyncSession, lot: Lot) -> list[LotItemRow]:
    return list((await session.execute(
        select(LotItemRow).where(LotItemRow.lot_id == lot.id).order_by(LotItemRow.position))).scalars())


def _clocks(lot: Lot, now: datetime | None) -> tuple[datetime, datetime]:
    """(rule clock, write stamp): an injected `now` is both; else the rules run at the lot's clock (the replay clock
    of a retro lot, `core.clock.lot_clock`) and rows are stamped with wall time."""
    if now is not None:
        return now, now
    wall = datetime.now(UTC)
    return lot_clock(lot, wall), wall


async def prefilter_stage(session: AsyncSession, lot: Lot, settings, now: datetime | None = None) -> None:
    now, stamp = _clocks(lot, now)
    if (manual := dismissed_reason(lot.raw)) is not None:  # removed by hand: a new card version keeps it out
        await _exclude(session, lot, manual, stamp)
        return
    cfg = await load_rule_config(session, settings)
    result = prefilter(LotView.from_row(lot, await _items(session, lot)), now, cfg, waived=waived_codes(lot.raw))
    lot.hard_checks = result.hard_checks
    if result.excluded:
        await _exclude(session, lot, result.reason, stamp)
    else:
        lot.excluded_reason = None
        lot.stage = stages.PREFILTERED


async def _exclude(session: AsyncSession, lot: Lot, reason: str | None, now: datetime) -> None:
    """Exclude the lot; an existing deal row stays (quotes, КП files) but is neutralised."""
    deal = (await session.execute(select(Deal).where(Deal.lot_id == lot.id))).scalar_one_or_none()
    if deal is not None:
        deal.met = None
        deal.priority = None
        deal.review_required = False
        deal.reason = f"исключено: {reason}"
        deal.lot_hash = lot.content_hash
        deal.updated_at = now
    lot.excluded_reason = reason
    lot.stage = stages.EXCLUDED


async def hardfilter_stage(session: AsyncSession, lot: Lot, settings, now: datetime | None = None) -> None:
    """H1-H5 with the facts read so far (docs_read): conclusive fail -> excluded, else the stage is unchanged."""
    now, stamp = _clocks(lot, now)
    cfg = await load_rule_config(session, settings)
    hard = hard_filters(LotView.from_row(lot, await _items(session, lot)), await _facts(session, lot), now, cfg)
    waived = waived_codes(lot.raw)
    lot.hard_checks = hard_checks_json(hard, waived)
    fails = [hard[k].why for k in HARD_CODES if hard[k].state == FAIL and k not in waived]
    if fails:
        await _exclude(session, lot, "; ".join(fails), stamp)


async def _vendor_vat(session: AsyncSession, items: list[ItemMatch]) -> dict:
    vendors = {it.offer.vendor for it in items if it.offer is not None and it.offer.vat is None and it.offer.vendor}
    if not vendors:
        return {}
    keys = {v.strip().casefold() for v in vendors}
    rows = (await session.execute(
        select(CatalogSku.vendor, CatalogSku.vat).where(
            func.lower(func.btrim(CatalogSku.vendor)).in_(keys), CatalogSku.vat.is_not(None)))).all()
    return vendor_vat_from_rows((r.vendor, r.vat) for r in rows)


async def _facts(session: AsyncSession, lot: Lot) -> Facts:
    rows = (await session.execute(
        select(Analysis).where(Analysis.lot_id == lot.id, Analysis.task.in_(("classify", "read_docs")),
                               Analysis.lot_hash == lot.content_hash).order_by(Analysis.id.desc())
    )).scalars().all()
    latest: dict[str, dict] = {}
    for row in rows:
        latest.setdefault(row.task, stages.analysis_facts(row.result))
    return merge_facts(latest.get("classify"), latest.get("read_docs"), lot.raw)


def merge_facts(classify: dict | None, read_docs: dict | None, raw: dict | None) -> Facts:
    """The lot's terms as scoring reads them (and the Excel export shows them): read_docs over classify, then
    the terms a plugin read by script from a structured card (`raw.card_facts`) over both where they are known."""
    facts = Facts.from_analyses(classify, read_docs)
    card = (raw or {}).get("card_facts") if isinstance(raw, dict) else None
    if isinstance(card, dict):
        facts = Facts.from_analyses(card, dataclasses.asdict(facts))
    return facts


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
            tier_out_of_band=m is not None and is_tier_match(m.offer_id, m.shortlist),
        ))
    return out


async def score_stage(session: AsyncSession, lot: Lot, settings, now: datetime | None = None) -> None:
    now, stamp = _clocks(lot, now)
    cfg = await load_rule_config(session, settings)
    items = await _items(session, lot)
    matches = await _matches(session, items)
    waived = waived_codes(lot.raw)
    result = evaluate(LotView.from_row(lot, items), await _facts(session, lot), matches, now, cfg,
                      vendor_vat=await _vendor_vat(session, matches), waived=waived)
    lot.hard_checks = hard_checks_json(result.hard, waived)
    if result.excluded_reason:
        await _exclude(session, lot, result.excluded_reason, stamp)
        return

    criteria = {code: check.to_json() for code, check in result.criteria.items()}
    criteria["_margin"] = result.margin.to_json()
    m = result.margin
    values = dict(
        criteria=criteria, met=result.met, offer_ex_vat=m.offer_ex_vat, cost_ex_vat=m.cost_ex_vat, margin=m.margin,
        headroom=m.headroom, priority=result.priority, reason=result.reason,
        review_required=result.review_required, lot_hash=lot.content_hash, updated_at=stamp,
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
