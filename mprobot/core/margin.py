"""Margin and headroom («оценка»), Decimal only.

Per line (one lot item priced at one store offer):
- VAT fraction: the offer's own VAT; else the vendor-level VAT stated by the catalog (the caller
  passes `vendor_vat`, see `vendor_vat_from_rows`); else 0.22. Any VAT not stated on the offer is
  flagged `vat_inferred` (C5 then asks for «проверка НДС»). A vendor's name (Cyrillic or not) says
  nothing about VAT: most Russian vendors' stated rows in the catalog are 22%.
- the store price includes VAT when the offer says `price_includes_vat=True`, is ex VAT when False;
  None is flagged `basis_inferred` and priced as included (the lower ex-VAT estimate), while the
  other reading (VAT on top) is kept as an alternative scenario for the НМЦ comparison;
- unit_ex_vat = price / (1 + vat) (or the price itself when VAT is on top), rounded;
- line_ex_vat = unit_ex_vat * qty, line_vat = line_ex_vat * vat, line_total = ex + vat;
- cost = line_ex_vat * (1 - discount% / 100) (vendor discount, settings), margin = ex - cost.
Every money value is ROUND_HALF_UP to 2 dp at the line; totals are sums of the rounded lines, so
they match a КП built from the same lines. A line needs qty > 0 and price > 0.

Headroom = НМЦ ex VAT - offer ex VAT, only when both bases are established: НМЦ VAT flag known
and every taxed line's store basis stated. НМЦ without VAT is used as is; НМЦ with VAT is brought
to ex VAT by the offer's own VAT mix (nmc * offer_ex / offer_with_vat). Unknown basis, unknown or
non-RUB НМЦ (the caller passes None) or an incomplete offer -> headroom None.

Priced at the НМЦ (`cap_to_nmc`, owner decision): when the offer at the catalog list price exceeds the НМЦ but our
cost fits it (cost ex VAT <= НМЦ ex VAT; both bases established), the КП goes at the НМЦ: revenue = НМЦ (ex VAT as
above), margin = НМЦ ex VAT - cost, headroom 0, `capped_to_nmc` set. Lines keep the list prices.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

CENT = Decimal("0.01")
STANDARD_VAT = Decimal("0.22")
ZERO = Decimal("0")
VENDOR_VAT_MIN_SHARE = Decimal("0.9")


def round2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def vendor_key(vendor: str | None) -> str | None:
    if not isinstance(vendor, str) or not vendor.strip():
        return None
    return vendor.strip().casefold()


def _vat(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() and 0 <= out < 1 else None


def vendor_vat_from_rows(rows: Iterable[tuple[Any, Any]],
                         min_share: Decimal = VENDOR_VAT_MIN_SHARE) -> dict[str, Decimal]:
    """{vendor key: VAT} from catalog (vendor, vat) rows: a vendor gets a VAT when its stated rows
    agree on one value in at least `min_share` of cases. Rows without VAT do not vote."""
    votes: dict[str, Counter] = {}
    for vendor, raw in rows:
        key, vat = vendor_key(vendor), _vat(raw)
        if key is not None and vat is not None:
            votes.setdefault(key, Counter())[vat.normalize()] += 1
    out = {}
    for key, counter in votes.items():
        value, n = counter.most_common(1)[0]
        if Decimal(n) / Decimal(sum(counter.values())) >= min_share:
            out[key] = value
    return out


@dataclass(frozen=True)
class Offer:
    """The store offer an item is matched to (a `catalog_skus` row, reduced)."""

    offer_id: str
    sku: str | None = None
    vendor: str | None = None
    family: str | None = None
    price: Decimal | None = None  # store retail price per unit
    vat: Decimal | None = None  # fraction; None = not labelled
    price_includes_vat: bool | None = None
    on_request: bool = False

    @property
    def priced(self) -> bool:
        return not self.on_request and self.price is not None and self.price > 0


def vat_fraction(offer: Offer, vendor_vat: Mapping[str, Decimal] | None = None) -> tuple[Decimal, bool]:
    """(VAT fraction, inferred?) for an offer. `vendor_vat` keys are `vendor_key` values."""
    if offer.vat is not None:
        return offer.vat, False
    key = vendor_key(offer.vendor)
    if vendor_vat and key is not None and key in vendor_vat:
        return Decimal(vendor_vat[key]), True
    return STANDARD_VAT, True


@dataclass(frozen=True)
class PricedLine:
    qty: Decimal
    vat: Decimal
    vat_inferred: bool
    basis_inferred: bool
    discount_pct: Decimal
    unit_ex_vat: Decimal
    line_ex_vat: Decimal
    line_vat: Decimal
    line_total: Decimal
    cost_ex_vat: Decimal
    margin: Decimal

    @property
    def basis_open(self) -> bool:
        """The store basis is unstated and matters (a taxed line)."""
        return self.basis_inferred and self.vat != 0


def price_line(qty: Decimal, offer: Offer, discount_pct: Decimal,
               vendor_vat: Mapping[str, Decimal] | None = None, *, includes: bool | None = None) -> PricedLine:
    """`includes` overrides an unstated store basis (None -> priced as VAT-included)."""
    if not offer.priced:
        raise ValueError(f"offer {offer.offer_id} has no positive price (on request or unknown)")
    if qty is None or qty <= 0:
        raise ValueError(f"offer {offer.offer_id}: quantity must be positive, got {qty}")
    vat, vat_inferred = vat_fraction(offer, vendor_vat)
    if offer.price_includes_vat is not None:
        includes = offer.price_includes_vat
    elif includes is None:
        includes = True
    unit_ex = round2(offer.price / (1 + vat)) if includes else round2(offer.price)
    line_ex = round2(unit_ex * qty)
    line_vat = round2(line_ex * vat)
    cost = round2(line_ex * (1 - discount_pct / 100))
    return PricedLine(
        qty=qty, vat=vat, vat_inferred=vat_inferred, basis_inferred=offer.price_includes_vat is None,
        discount_pct=discount_pct, unit_ex_vat=unit_ex, line_ex_vat=line_ex, line_vat=line_vat,
        line_total=line_ex + line_vat, cost_ex_vat=cost, margin=line_ex - cost,
    )


@dataclass(frozen=True)
class MarginResult:
    complete: bool  # every item priced; totals are None otherwise
    offer_ex_vat: Decimal | None
    vat_total: Decimal | None
    offer_with_vat: Decimal | None
    cost_ex_vat: Decimal | None
    margin: Decimal | None
    margin_pct: Decimal | None  # of the offer ex VAT
    discount_pct: Decimal | None  # effective: 1 - cost / offer
    nmc_ex_vat: Decimal | None
    headroom: Decimal | None
    vat_inferred: bool = False
    lines: tuple[PricedLine, ...] = ()
    basis_inferred: bool = False  # some taxed line has no stated store basis
    # plausible (offer ex VAT, offer with VAT) totals: one when the basis is stated, else the
    # VAT-included reading first and the VAT-on-top reading second
    scenarios: tuple[tuple[Decimal, Decimal], ...] = ()
    capped_to_nmc: bool = False  # the list price exceeds the НМЦ, the cost fits: priced at the НМЦ

    def to_json(self) -> dict:
        def s(v: Decimal | None) -> str | None:
            return None if v is None else str(v)

        return {
            "is_estimate": True, "vat_basis": "ex_vat", "complete": self.complete,
            "offer_ex_vat": s(self.offer_ex_vat), "vat_total": s(self.vat_total),
            "offer_with_vat": s(self.offer_with_vat), "discount_pct": s(self.discount_pct),
            "cost_ex_vat": s(self.cost_ex_vat), "margin": s(self.margin), "margin_pct": s(self.margin_pct),
            "nmc_ex_vat": s(self.nmc_ex_vat), "headroom": s(self.headroom), "vat_inferred": self.vat_inferred,
            "basis_inferred": self.basis_inferred, "capped_to_nmc": self.capped_to_nmc,
        }


def nmc_ex_vat(nmc: Decimal | None, nmc_with_vat: bool | None, offer_ex: Decimal,
               offer_with: Decimal) -> Decimal | None:
    if nmc is None or nmc_with_vat is None:
        return None
    if nmc_with_vat is False:
        return round2(nmc)
    if offer_with == 0:
        return None
    return round2(nmc * offer_ex / offer_with)


def _totals(lines: Sequence[PricedLine]) -> tuple[Decimal, Decimal]:
    ex = sum((line.line_ex_vat for line in lines), ZERO)
    return ex, ex + sum((line.line_vat for line in lines), ZERO)


def compute_margin(lines: Sequence[PricedLine], *, complete: bool, nmc: Decimal | None,
                   nmc_with_vat: bool | None, alt_lines: Sequence[PricedLine] | None = None) -> MarginResult:
    """`alt_lines`: the same lines priced with VAT on top where the store basis is unstated."""
    inferred = any(line.vat_inferred for line in lines)
    basis_open = any(line.basis_open for line in lines)
    if not complete or not lines:
        return MarginResult(False, None, None, None, None, None, None, None, None, None, inferred, tuple(lines),
                            basis_open)
    ex, with_vat = _totals(lines)
    vat = with_vat - ex
    cost = sum((line.cost_ex_vat for line in lines), ZERO)
    margin = ex - cost
    scenarios = [(ex, with_vat)]
    if basis_open and alt_lines:
        scenarios.append(_totals(alt_lines))
    nmc_ex = None if basis_open else nmc_ex_vat(nmc, nmc_with_vat, ex, with_vat)
    return MarginResult(
        complete=True, offer_ex_vat=ex, vat_total=vat, offer_with_vat=with_vat, cost_ex_vat=cost, margin=margin,
        margin_pct=round2(margin * 100 / ex) if ex else None,
        discount_pct=round2((1 - cost / ex) * 100) if ex else None,
        nmc_ex_vat=nmc_ex, headroom=None if nmc_ex is None else nmc_ex - ex,
        vat_inferred=inferred, lines=tuple(lines), basis_inferred=basis_open, scenarios=tuple(scenarios),
    )


def cap_to_nmc(result: MarginResult, nmc: Decimal | None, nmc_with_vat: bool | None) -> MarginResult:
    """`result` priced at the НМЦ when its list-price offer exceeds the НМЦ and its cost fits; else unchanged."""
    if (not result.complete or result.nmc_ex_vat is None or nmc is None or nmc_with_vat is None
            or result.headroom is None or result.headroom >= 0 or result.cost_ex_vat > result.nmc_ex_vat):
        return result
    ex = result.nmc_ex_vat
    with_vat = round2(nmc) if nmc_with_vat else round2(ex * result.offer_with_vat / result.offer_ex_vat)
    margin = ex - result.cost_ex_vat
    return replace(
        result, offer_ex_vat=ex, vat_total=with_vat - ex, offer_with_vat=with_vat, margin=margin,
        margin_pct=round2(margin * 100 / ex) if ex else None,
        discount_pct=round2((1 - result.cost_ex_vat / ex) * 100) if ex else None,
        headroom=ZERO, capped_to_nmc=True,
    )
