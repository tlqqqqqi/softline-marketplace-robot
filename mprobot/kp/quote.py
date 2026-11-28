"""КП as a versioned quote: lines, Decimal arithmetic, revisions.

Money rules (Decimal at full precision through unit x qty; each line amount ROUND_HALF_UP to kopecks;
quote totals = sums of the rounded lines):
- a price that includes VAT (catalog «included»/«exempt»): `line_total = gross_unit * qty`,
  `line_vat = line_total * vat / (1 + vat)`, `line_ex_vat = line_total - line_vat`.
- an ex-VAT price (catalog «on_top», or a manager override, which is ex VAT per the PATCH contract and
  wins over the catalog price and the discount): `line_ex_vat = unit * qty`, `line_vat = line_ex_vat * vat`,
  `line_total = line_ex_vat + line_vat`.
- the line discount applies to the catalog unit price before qty, unrounded.
- `unit_price` stored on the line is ex VAT (the override itself when there is one).
- a line without qty, price, VAT, or with a positive VAT whose price basis (incl./excl.) is unknown and
  no override, is unpriced: amounts 0, quote totals None, the reason in `note`. An unpriced quote is never
  rendered, and the automatic path (`source="auto"`) refuses it outright, as it refuses a deal below 5/5
  or a match that needs checking; a manager draft (`source="manager"`) is allowed for review.

Priced down to the НМЦ (owner decision): when scoring passed C5 on our cost although the catalog list price is
above the НМЦ (the deal's C5 carries `FLAG_NMC_CAPPED`), a new revision built from the catalog gets one line
discount on every line, the smallest one in 0.01% steps that brings the КП total (with VAT for an НМЦ with VAT, ex
VAT for one without) to the НМЦ or below; `note` says «цена снижена до НМЦ». An unknown НМЦ VAT basis, a non-RUB
НМЦ or an unpriced line: no change. The automatic path (build and issue) re-checks the rounded quote against both
limits (`nmc_cap_problems`): total within the НМЦ, revenue ex VAT not below our current cost (`current_cost`); when no
0.01% step fits (the discount would reach 100%) or a limit is broken or unknown, no automatic КП: the manager's
draft keeps the list prices with «цена не укладывается в НМЦ» in `note`.

Concurrency: every revision writer locks the lot, the deal and its quotes in the shared order
Lot -> Deal -> Quote (`mprobot.core.locks`) before choosing the base revision or allocating a new one;
price edits name the base revision they were made on and get `QuoteConflict` when it is no longer
the latest. A new revision supersedes every earlier one (and so their files).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.tier import TIER_CONFIRM, tier_unconfirmed
from mprobot.config import Settings
from mprobot.core.clock import lot_clock
from mprobot.core.locks import lock_lot_chain
from mprobot.core.score import FLAG_NMC_CAPPED
from mprobot.core.stages import analysis_facts
from mprobot.db.models import Analysis, CatalogSku, Deal, KpFile, Lot, LotItem, Match, Quote, QuoteLine
from mprobot.web.schemas import KpFileOut, QuoteLineOut, QuoteOut

MSK = ZoneInfo("Europe/Moscow")
CENT = Decimal("0.01")
ZERO = Decimal("0.00")
HUNDRED = Decimal("100")
MONEY_LIMIT = Decimal("1e12")  # NUMERIC(14, 2): amounts and totals stay below it


class QuoteError(Exception):
    """The quote cannot be built, edited or issued; the message is for the manager (Russian)."""


class QuoteConflict(QuoteError):
    """The revision the caller worked on is no longer the latest one (HTTP 409 for the API)."""


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def today_msk(now: datetime | None = None) -> date:
    return (now or datetime.now(MSK)).astimezone(MSK).date()


@dataclass(frozen=True)
class LineInput:
    position: int
    lot_item_id: int | None
    offer_id: str | None
    sku: str | None
    name: str
    qty: Decimal | None
    unit: str | None
    catalog_price: Decimal | None
    price_includes_vat: bool | None
    vat: Decimal | None  # fraction
    catalog_price_at: datetime | None
    discount_pct: Decimal | None
    override_price: Decimal | None  # ex VAT


@dataclass(frozen=True)
class LineAmounts:
    vat_mode: str
    unit_price: Decimal  # ex VAT
    line_ex_vat: Decimal
    line_vat: Decimal
    line_total: Decimal


def vat_mode(vat: Decimal | None, includes_vat: bool | None) -> str:
    """Basis of the catalog price: `unknown` when the VAT rate, or for a positive rate the basis, is unknown."""
    if vat is None:
        return "unknown"
    if vat == 0:
        return "exempt"
    if includes_vat is None:
        return "unknown"
    return "included" if includes_vat else "on_top"


def _discounted(line: LineInput) -> Decimal:
    price = line.catalog_price
    return price * (HUNDRED - line.discount_pct) / HUNDRED if line.discount_pct else price


@dataclass(frozen=True)
class LineGap:
    """One value a line lacks to be priced: `field` is what the manager fills in (qty | vat_mode |
    unit_price | offer), `reason` the note text after the line label."""
    field: str
    reason: str
    ask: str  # what the deal page tells the manager to do, after «Позиция N: »


def line_gaps(line: LineInput) -> list[LineGap]:
    """Every value the line lacks to be priced (empty = it can be priced). The one rule set behind the
    quote note, the КП refusal and the deal page checklist (`mprobot.kp.readiness`)."""
    gaps = []
    if line.qty is None or line.qty <= 0:
        gaps.append(LineGap("qty", "количество не указано", "укажите количество"))
    if line.vat is None:
        gaps.append(LineGap("vat_mode", "НДС не определён", "укажите НДС (22% / без НДС)"))
    if line.override_price is None:
        if line.catalog_price is None:
            if line.offer_id is None:
                gaps.append(LineGap("offer", "нет цены", "товар каталога не подобран - укажите цену"))
            else:
                gaps.append(LineGap("unit_price", "нет цены", "нет цены каталога - укажите цену"))
        elif line.vat is not None and vat_mode(line.vat, line.price_includes_vat) == "unknown":
            gaps.append(LineGap("unit_price", "не известно, включён ли НДС в цену",
                                "не известно, включён ли НДС в цену каталога - укажите цену без НДС "
                                "или выберите «Без НДС»"))
    return gaps


def price_problem(line: LineInput) -> str | None:
    """Why a line cannot be priced (its first gap), for `quote.note`; None when it can."""
    gaps = line_gaps(line)
    return f"{line.sku or line.name}: {gaps[0].reason}" if gaps else None


def gross_unit_price(line: LineInput) -> Decimal | None:
    """Unit price with VAT at full precision (what «Цена» shows), or None for an unpriced line."""
    if price_problem(line) is not None:
        return None
    if line.override_price is not None:
        return line.override_price * (1 + line.vat)
    unit = _discounted(line)
    return unit if vat_mode(line.vat, line.price_includes_vat) in ("included", "exempt") else unit * (1 + line.vat)


def price_line(line: LineInput) -> LineAmounts | None:
    """Amounts for one line, or None when it cannot be priced (see `price_problem`)."""
    if price_problem(line) is not None:
        return None
    vat = line.vat
    mode = vat_mode(vat, line.price_includes_vat)
    if line.override_price is not None and mode == "unknown":
        mode = "on_top"  # the manager price is ex VAT: VAT goes on top whatever the catalog basis
    if line.override_price is not None or mode == "on_top":
        unit_ex = line.override_price if line.override_price is not None else _discounted(line)
        ex = money(unit_ex * line.qty)
        line_vat = money(ex * vat)
        total = ex + line_vat
    else:
        gross = _discounted(line)
        total = money(gross * line.qty)
        line_vat = money(total * vat / (1 + vat))
        ex = total - line_vat
        unit_ex = gross / (1 + vat)
    return LineAmounts(mode, money(unit_ex), ex, line_vat, total)


def display_price(gross_unit: Decimal, qty: Decimal, line_total: Decimal) -> Decimal:
    """«Цена» for the document: the gross unit price at 2 dp, or with more digits (up to 6) when 2 dp
    times qty would not give the line total. Never derived from the rounded line total."""
    for places in range(2, 7):
        price = gross_unit.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        if money(price * qty) == line_total:
            return price
    return gross_unit.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def validity(today: date, buyer_min_days: int | None, default_days: int) -> tuple[int, date]:
    days = max(buyer_min_days or 0, default_days)
    return days, today + timedelta(days=days)


def payment_terms_text(cls: Mapping) -> str:
    kind = cls.get("payment_type")
    days = cls.get("payment_days")
    tail = f" в течение {days} дней" if days else ""
    if kind == "prepay":
        return "Предоплата"
    if kind == "postpay":
        return "Постоплата" + tail
    if kind == "mixed":
        return "Частичная предоплата, остаток" + (tail or " по условиям договора")
    return "в соответствии с условиями закупки"


def delivery_terms_text(cls: Mapping) -> str:
    days = cls.get("delivery_days")
    return f"в течение {days} дней" if days else "в соответствии с условиями закупки"


async def lot_classification(session: AsyncSession, lot_id: int, lot_hash: str | None = None) -> dict:
    """Latest `classify` facts, gaps (None or "unknown") filled by the latest `read_docs` facts. With
    `lot_hash`, only results made from that lot version count (the terms a revision was built on), as in
    scoring."""
    merged: dict = {}
    for task in ("classify", "read_docs"):
        query = select(Analysis.result).where(Analysis.lot_id == lot_id, Analysis.task == task)
        if lot_hash is not None:
            query = query.where(Analysis.lot_hash == lot_hash)
        row = (await session.execute(
            query.order_by(Analysis.created_at.desc(), Analysis.id.desc()).limit(1)
        )).scalar_one_or_none()
        for key, value in analysis_facts(row).items():
            if merged.get(key) in (None, "unknown"):
                merged[key] = value
    return merged


def _problems(lines: list[LineInput]) -> list[str]:
    return [p for p in (price_problem(ln) for ln in lines) if p]


async def lock_deal(session: AsyncSession, deal_id: int) -> tuple[Deal, Lot]:
    """Lock the deal's lot, the deal and its quotes in the shared order Lot -> Deal -> Quote (the one the
    collector's stale marking uses too) for this transaction, and reload them."""
    chain = await lock_lot_chain(session, deal_id=deal_id)
    if chain is None:
        raise QuoteError(f"сделка {deal_id} не найдена")
    deal = next(d for d in chain.deals if d.id == deal_id)
    return deal, chain.lot


def auto_gate(deal: Deal) -> None:
    if deal.met != 5:
        raise QuoteError(f"автоматическое КП только для сделок 5/5 (сейчас {deal.met}/5)")


async def _write_revision(
    session: AsyncSession, deal: Deal, lot: Lot, lines: list[LineInput], settings: Settings, *,
    source: str, created_by: str | None, today: date | None,
) -> Quote:
    cls = await lot_classification(session, lot.id, lot.content_hash)
    if today is None:  # a retro lot is dated by its replay clock, any other by today (MSK)
        today = today_msk(lot_clock(lot, datetime.now(UTC)))
    days, until = validity(today, cls.get("kp_validity_min_days"), settings.kp_default_validity_days)
    revision = (await session.execute(
        select(func.coalesce(func.max(Quote.revision), 0)).where(Quote.deal_id == deal.id)
    )).scalar_one() + 1
    await session.execute(
        update(Quote).where(Quote.deal_id == deal.id, Quote.status != "superseded").values(status="superseded")
    )
    amounts = [price_line(ln) for ln in lines]
    problems = _problems(lines)
    complete = not problems and bool(lines)
    if not lines:
        problems = ["нет позиций"]
    quote = Quote(
        deal_id=deal.id, revision=revision, status="draft", source=source, lot_hash=lot.content_hash,
        validity_days=days, valid_until=until, created_by=created_by,
        total_ex_vat=sum((a.line_ex_vat for a in amounts), ZERO) if complete else None,
        vat_total=sum((a.line_vat for a in amounts), ZERO) if complete else None,
        total_with_vat=sum((a.line_total for a in amounts), ZERO) if complete else None,
        note="; ".join(problems) or None,
    )
    session.add(quote)
    await session.flush()
    for ln, a in zip(lines, amounts, strict=True):
        session.add(QuoteLine(
            quote_id=quote.id, position=ln.position, lot_item_id=ln.lot_item_id, offer_id=ln.offer_id, sku=ln.sku,
            name=ln.name, qty=ln.qty if ln.qty is not None else Decimal("0"), unit=ln.unit,
            catalog_price=ln.catalog_price, catalog_price_at=ln.catalog_price_at, vat=ln.vat,
            vat_mode=a.vat_mode if a else vat_mode(ln.vat, ln.price_includes_vat),
            discount_pct=ln.discount_pct, override_price=ln.override_price,
            unit_price=a.unit_price if a else ZERO, line_ex_vat=a.line_ex_vat if a else ZERO,
            line_vat=a.line_vat if a else ZERO, line_total=a.line_total if a else ZERO,
        ))
    deal.kp_status = "pending"
    deal.updated_at = datetime.now(UTC)
    await session.flush()
    return quote


async def item_lines(
    session: AsyncSession, lot_id: int, discount_pct: Decimal | None = None,
) -> tuple[list, list[LineInput]]:
    """The lot's items with their matches and a catalog price snapshot: (rows, pricing input per item)."""
    rows = (await session.execute(
        select(LotItem, Match, CatalogSku)
        .outerjoin(Match, Match.lot_item_id == LotItem.id)
        .outerjoin(CatalogSku, CatalogSku.offer_id == Match.offer_id)
        .where(LotItem.lot_id == lot_id).order_by(LotItem.position)
    )).all()
    lines = [
        LineInput(
            position=item.position, lot_item_id=item.id, offer_id=sku.offer_id if sku else None,
            sku=sku.sku if sku else (match.sku if match else None),
            name=sku.name if sku else item.name, qty=item.qty, unit=item.unit,
            catalog_price=sku.price if sku else None, price_includes_vat=sku.price_includes_vat if sku else None,
            vat=sku.vat if sku else None, catalog_price_at=sku.updated_at if sku else None,
            discount_pct=discount_pct, override_price=None,
        )
        for item, match, sku in rows
    ]
    return rows, lines


def _nmc_total(lines: list[LineInput], with_vat: bool) -> Decimal:
    amounts = [price_line(ln) for ln in lines]
    return sum((a.line_total if with_vat else a.line_ex_vat for a in amounts), ZERO)


def cap_to_nmc(lines: list[LineInput], nmc: Decimal | None, nmc_with_vat: bool | None) -> list[LineInput] | None:
    """The lines with one discount that brings the КП total to the НМЦ (see the module doc), or None when the
    lines cannot or need not be capped."""
    if (nmc is None or nmc <= 0 or nmc_with_vat is None or not lines or _problems(lines)
            or any(ln.override_price is not None for ln in lines)):
        return None
    if _nmc_total(lines, nmc_with_vat) <= nmc:
        return None
    base = max((ln.discount_pct or ZERO) for ln in lines)
    full = _nmc_total([replace(ln, discount_pct=None) for ln in lines], nmc_with_vat)
    pct = max(base, (HUNDRED * (1 - nmc / full)).quantize(CENT, rounding=ROUND_CEILING))
    while pct < HUNDRED:
        capped = [replace(ln, discount_pct=pct) for ln in lines]
        if _nmc_total(capped, nmc_with_vat) <= nmc:
            return capped
        pct += CENT
    return None


def _nmc_capped_by_scoring(deal: Deal) -> bool:
    c5 = (deal.criteria or {}).get("C5")
    return isinstance(c5, dict) and FLAG_NMC_CAPPED in (c5.get("flags") or [])


NMC_UNFIT = "цена не укладывается в НМЦ"


BELOW_COST = "ниже себестоимости"


def _rub(lot: Lot) -> bool:
    return (lot.currency or "RUB").upper() in ("RUB", "RUR")


async def current_cost(session: AsyncSession, settings: Settings, lines: list[LineInput]) -> Decimal | None:
    """Our cost ex VAT for these lines now: each line's CURRENT catalog price (the store SKU as it is now, not
    the price saved on the line, nor the manager price) minus the vendor's discount, by `core.margin.price_line`;
    a line without an offer keeps its saved snapshot. None when some line lacks a price, qty or VAT basis, or its
    offer has left the catalog (or is withdrawn: `active` false)."""
    from mprobot.core.margin import Offer
    from mprobot.core.margin import price_line as cost_line
    from mprobot.core.rule_config import load_rule_config

    if not lines:
        return None
    ids = {ln.offer_id for ln in lines if ln.offer_id}
    skus = {row[0]: row for row in (await session.execute(
        select(CatalogSku.offer_id, CatalogSku.vendor, CatalogSku.price, CatalogSku.vat,
               CatalogSku.price_includes_vat).where(CatalogSku.offer_id.in_(ids), CatalogSku.active.is_(True))
    )).all()} if ids else {}
    cfg = await load_rule_config(session, settings)
    total = ZERO
    for ln in lines:
        if ln.offer_id:
            if ln.offer_id not in skus:
                return None
            _, vendor, price, vat, includes = skus[ln.offer_id]
        else:
            vendor, price, vat, includes = None, ln.catalog_price, ln.vat, ln.price_includes_vat
        if price is None or price <= 0 or ln.qty is None or ln.qty <= 0 or vat is None or (
                vat != 0 and includes is None):
            return None
        offer = Offer(offer_id=ln.offer_id or "", vendor=vendor, price=price, vat=vat,
                      price_includes_vat=True if vat == 0 else includes)
        total += cost_line(ln.qty, offer, cfg.discount_for(vendor)).cost_ex_vat
    return total


def nmc_cap_problems(deal: Deal, lot: Lot, total_ex_vat: Decimal | None,
                     total_with_vat: Decimal | None, cost_ex_vat: Decimal | None) -> list[str]:
    """Why an automatic КП may not go out (build and issue): its rounded total must be within the НМЦ (on the
    НМЦ's VAT basis; an unknown basis is read conservatively as with VAT) and its revenue ex VAT not below our
    current cost (`current_cost`), whatever scoring decided (the catalog price may have changed since). Priced
    down to the НМЦ by scoring (`FLAG_NMC_CAPPED`): either limit unknown counts as not met. Otherwise a missing
    НМЦ or cost is not checked."""
    strict = _nmc_capped_by_scoring(deal)
    problems = []
    if not _rub(lot) or lot.nmc is None or lot.nmc_with_vat is None:
        if strict:
            problems.append(f"{NMC_UNFIT}: НМЦ или её НДС не определены")
        elif _rub(lot) and lot.nmc is not None and (total_with_vat is None or total_with_vat > lot.nmc):
            problems.append(f"{NMC_UNFIT}: итог КП с НДС выше НМЦ {lot.nmc} (НДС в НМЦ не раскрыт)")
    else:
        total = total_with_vat if lot.nmc_with_vat else total_ex_vat
        if total is None or total > lot.nmc:
            problems.append(f"{NMC_UNFIT}: итог КП выше НМЦ {lot.nmc}")
    if cost_ex_vat is None or total_ex_vat is None:
        # an automatic КП goes out only against a known cost of every line (a withdrawn or unpriced offer = unknown)
        problems.append("себестоимость не определена: сверить цену КП с ней нельзя")
    elif total_ex_vat < cost_ex_vat:
        problems.append(f"цена КП {BELOW_COST} {cost_ex_vat} без НДС")
    return problems


def below_cost_problem(cost_ex_vat: Decimal | None, total_ex_vat: Decimal | None, overridden: bool) -> str | None:
    """A manager revision whose revenue ex VAT is below our current cost (`current_cost`) goes out only after
    an explicit price edit (a manager price on some line); else the blocking reason."""
    if overridden or cost_ex_vat is None or total_ex_vat is None or total_ex_vat >= cost_ex_vat:
        return None
    return f"цена КП {BELOW_COST} {cost_ex_vat} без НДС: укажите цену вручную"


async def create_quote(
    session: AsyncSession, deal_id: int, settings: Settings, *, source: str = "auto",
    created_by: str | None = None, discount_pct: Decimal | None = None, today: date | None = None,
) -> Quote:
    """New revision from the deal's lot items, their matches and a catalog price snapshot.

    `source="auto"` (the robot) requires 5/5, a verified match and a full price for every line;
    `source="manager"` builds a draft whatever is missing, for review.
    """
    deal, lot = await lock_deal(session, deal_id)
    if source == "auto":
        auto_gate(deal)
    rows, lines = await item_lines(session, lot.id, discount_pct)
    capped = None
    if _rub(lot) and (source == "auto" or _nmc_capped_by_scoring(deal)):
        # the automatic КП reads an НМЦ of unknown VAT basis conservatively, as with VAT
        basis = True if source == "auto" and lot.nmc_with_vat is None else lot.nmc_with_vat
        capped = cap_to_nmc(lines, lot.nmc, basis)
    lines = capped or lines
    cost = await current_cost(session, settings, lines)
    if source == "auto":
        unverified = [
            f"{(sku.sku if sku else None) or item.name}: соответствие требует проверки"
            for item, match, sku in rows if match is None or sku is None or match.needs_check
        ]
        tiered = [f"{sku.sku or item.name}: {TIER_CONFIRM}" for (item, match, sku), ln in zip(rows, lines, strict=True)
                  if sku is not None and tier_unconfirmed(match, ln.offer_id, ln.override_price)]
        problems = unverified + tiered + _problems(lines) + ([] if lines else ["нет позиций"])
        if problems:
            raise QuoteError("автоматическое КП не построено: " + "; ".join(problems))
        amounts = [price_line(ln) for ln in lines]  # never at over-budget or below-cost prices
        cap_problems = nmc_cap_problems(deal, lot, sum((a.line_ex_vat for a in amounts), ZERO),
                                        sum((a.line_total for a in amounts), ZERO), cost)
        if cap_problems:
            raise QuoteError("автоматическое КП не построено: " + "; ".join(cap_problems))
    quote = await _write_revision(session, deal, lot, lines, settings, source=source, created_by=created_by,
                                  today=today)
    unfit = (capped is None and _nmc_capped_by_scoring(deal)
             and any(p.startswith(NMC_UNFIT) for p in nmc_cap_problems(deal, lot, quote.total_ex_vat,
                                                                         quote.total_with_vat, cost)))
    below = None if source == "auto" else below_cost_problem(
        cost, quote.total_ex_vat, any(ln.override_price is not None for ln in lines))
    if capped or unfit or below:
        quote.note = "; ".join(p for p in (quote.note, FLAG_NMC_CAPPED if capped else None,
                                           NMC_UNFIT if unfit else None, below) if p)
        await session.flush()
    return quote


async def auto_line_problems(session: AsyncSession, quote: Quote) -> list[str]:
    """Why an automatic revision may no longer be issued, line by line: each persisted line must still
    have the same verified match (not removed, not re-pointed, not needing a check, not an out-of-band tier
    whose price the manager has not set) and a complete price,
    quantity and VAT snapshot whose amounts reproduce the persisted ones."""
    lines = await quote_lines(session, quote.id)
    if not lines:
        return ["нет позиций"]
    item_ids = [ln.lot_item_id for ln in lines if ln.lot_item_id is not None]
    matches = {m.lot_item_id: m for m in (await session.execute(
        select(Match).where(Match.lot_item_id.in_(item_ids)).execution_options(populate_existing=True)
    )).scalars()} if item_ids else {}
    problems = []
    for ln in lines:
        label = ln.sku or ln.name
        match = matches.get(ln.lot_item_id)
        if match is None:
            problems.append(f"{label}: соответствие удалено")
            continue
        if match.offer_id != ln.offer_id:
            problems.append(f"{label}: соответствие изменилось")
            continue
        if match.needs_check:
            problems.append(f"{label}: соответствие требует проверки")
            continue
        if tier_unconfirmed(match, ln.offer_id, ln.override_price):
            problems.append(f"{label}: {TIER_CONFIRM}")
            continue
        inp = line_input(ln)
        problem = price_problem(inp)
        if problem:
            problems.append(problem)
            continue
        a = price_line(inp)
        if (a.unit_price, a.line_ex_vat, a.line_vat, a.line_total) != (
                ln.unit_price, ln.line_ex_vat, ln.line_vat, ln.line_total):
            problems.append(f"{label}: суммы не совпадают со снимком цены")
    return problems


async def current_quote(session: AsyncSession, deal_id: int) -> Quote | None:
    return (await session.execute(
        select(Quote).where(Quote.deal_id == deal_id).order_by(Quote.revision.desc()).limit(1)
    )).scalar_one_or_none()


async def quote_lines(session: AsyncSession, quote_id: int) -> list[QuoteLine]:
    return list((await session.execute(
        select(QuoteLine).where(QuoteLine.quote_id == quote_id).order_by(QuoteLine.position)
    )).scalars())


async def edit_prices(
    session: AsyncSession, deal_id: int, prices: Mapping[int, Decimal], settings: Settings, *,
    base_revision: int, created_by: str | None = None, today: date | None = None,
    qtys: Mapping[int, Decimal] | None = None, vats: Mapping[int, Decimal] | None = None,
) -> Quote:
    """PATCH prices: `{position: unit price ex VAT}` (and optionally `qtys`/`vats`: `{position: qty > 0}`,
    `{position: VAT fraction}`) on revision `base_revision` -> a new manager revision; snapshots are kept.
    Manager values live on the lines, so every later edit (built from the previous revision's lines)
    carries them forward, as it does an override price. Raises QuoteConflict when `base_revision` is no
    longer the latest, or when it is stale or was built from another lot version (its lines may be
    obsolete: build a fresh КП first)."""
    qtys, vats = qtys or {}, vats or {}
    deal, lot = await lock_deal(session, deal_id)
    base = await current_quote(session, deal_id)
    if base is None:
        raise QuoteError("КП ещё не сформировано")
    if base.revision != base_revision:
        raise QuoteConflict(
            f"КП уже изменено: последняя ревизия {base.revision}, правка сделана по ревизии {base_revision}")
    if base.status == "stale" or base.lot_hash != lot.content_hash:
        raise QuoteConflict(
            f"ревизия {base.revision} устарела: закупка изменилась, сначала сформируйте КП заново")
    old = await quote_lines(session, base.id)
    unknown = (set(prices) | set(qtys) | set(vats)) - {ln.position for ln in old}
    if unknown:
        raise QuoteError(f"нет позиций: {sorted(unknown)}")
    for pos, price in prices.items():
        if price is None or price < 0:
            raise QuoteError(f"позиция {pos}: цена должна быть неотрицательной")
    for pos, qty in qtys.items():
        if qty is None or qty <= 0:
            raise QuoteError(f"позиция {pos}: количество должно быть больше нуля")
    for pos, vat in vats.items():
        if vat is None or not 0 <= vat < 1:
            raise QuoteError(f"позиция {pos}: недопустимая ставка НДС")
    lines = []
    for ln in old:
        inp = draft_input(ln)
        if ln.position in prices:
            inp = replace(inp, override_price=money(Decimal(prices[ln.position])))
        if ln.position in qtys:
            inp = replace(inp, qty=Decimal(qtys[ln.position]))
        if ln.position in vats:
            inp = _with_vat(inp, Decimal(vats[ln.position]))
        lines.append(inp)
    amounts = [a for a in map(price_line, lines) if a is not None]
    if sum((a.line_total for a in amounts), ZERO) >= MONEY_LIMIT:
        raise QuoteError("сумма КП слишком велика: проверьте цену и количество")
    return await _write_revision(session, deal, lot, lines, settings, source="manager", created_by=created_by,
                                 today=today)


def _with_vat(inp: LineInput, vat: Decimal) -> LineInput:
    """A manager VAT rate on a line. A catalog price stated without VAT («exempt») says nothing about
    whether it would include a positive rate: the basis becomes unknown (a manager price, ex VAT, still
    prices the line)."""
    basis = inp.price_includes_vat
    if vat > 0 and (inp.vat is None or inp.vat == 0):
        basis = None
    return replace(inp, vat=vat, price_includes_vat=basis)


def draft_input(ln: QuoteLine) -> LineInput:
    """A persisted line as input for its next revision (a stored qty 0 is «not given»)."""
    return replace(line_input(ln), qty=ln.qty if ln.qty > 0 else None)


def line_input(ln: QuoteLine) -> LineInput:
    """A persisted line back as pricing input (for the document's unit price)."""
    basis = {"included": True, "on_top": False, "exempt": True}
    return LineInput(
        position=ln.position, lot_item_id=ln.lot_item_id, offer_id=ln.offer_id, sku=ln.sku, name=ln.name,
        qty=ln.qty, unit=ln.unit, catalog_price=ln.catalog_price, price_includes_vat=basis.get(ln.vat_mode),
        vat=ln.vat, catalog_price_at=ln.catalog_price_at, discount_pct=ln.discount_pct,
        override_price=ln.override_price,
    )


def file_url(deal_id: int, revision: int, kind: str) -> str:
    return f"/api/files/kp/{deal_id}/{revision}.{kind}"


async def quote_out(session: AsyncSession, quote: Quote) -> QuoteOut:
    """The API shape of one revision (the API lane serves files at `file_url`)."""
    await session.refresh(quote)
    lines = await quote_lines(session, quote.id)
    files = (await session.execute(select(KpFile).where(KpFile.quote_id == quote.id).order_by(KpFile.kind))).scalars()
    return QuoteOut(
        id=quote.id, revision=quote.revision, status=quote.status, source=quote.source,
        total_ex_vat=quote.total_ex_vat, vat_total=quote.vat_total, total_with_vat=quote.total_with_vat,
        validity_days=quote.validity_days, valid_until=quote.valid_until, created_at=quote.created_at,
        lines=[QuoteLineOut(
            position=ln.position, lot_item_id=ln.lot_item_id, offer_id=ln.offer_id, sku=ln.sku, name=ln.name,
            qty=ln.qty, unit=ln.unit, catalog_price=ln.catalog_price, override_price=ln.override_price,
            unit_price=ln.unit_price, vat_mode=ln.vat_mode, vat=ln.vat, line_ex_vat=ln.line_ex_vat,
            line_vat=ln.line_vat, line_total=ln.line_total,
        ) for ln in lines],
        files=[KpFileOut(kind=f.kind, url=file_url(quote.deal_id, quote.revision, f.kind), size_bytes=f.size_bytes)
               for f in files],
    )


async def revise_line_price(
    session: AsyncSession, quote_id: int, line_id: int, unit_price: Decimal | None, *, by: str,
    qty: Decimal | None = None, vat: Decimal | None = None,
) -> int:
    """API entry point: one line's manager edit (ex-VAT unit price, qty, VAT fraction; None = unchanged)
    -> new manager revision; returns the new quote id.

    `quote_id` is the revision the caller saw; QuoteConflict when it is no longer the latest (checked
    under the deal lock). Does not commit; earlier revisions (and so their files) become superseded.
    Uses the process settings for the default validity.
    """
    from mprobot.config import get_settings

    quote = await session.get(Quote, quote_id)
    if quote is None:
        raise QuoteError(f"КП {quote_id} не найдено")
    line = await session.get(QuoteLine, line_id)
    if line is None or line.quote_id != quote_id:
        raise QuoteError(f"позиция {line_id} не относится к КП {quote_id}")
    if unit_price is None and qty is None and vat is None:
        raise QuoteError("укажите цену, количество или НДС")
    pos = line.position
    new = await edit_prices(session, quote.deal_id, {} if unit_price is None else {pos: unit_price}, get_settings(),
                            base_revision=quote.revision, created_by=by,
                            qtys={} if qty is None else {pos: qty}, vats={} if vat is None else {pos: vat})
    return new.id
