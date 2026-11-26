"""Margin and headroom («оценка»), Decimal only.

Per line (one lot item priced at one store offer):
- VAT fraction from the offer; when the store gives none: 0 for registry (Russian) software, else
  0.22, and the line is flagged `vat_inferred`;
- the store price includes VAT unless the offer says `price_includes_vat=False`; None counts as
  included (store labels read «Цена включает НДС») and is flagged `basis_inferred`;
- unit_ex_vat = price / (1 + vat) (or the price itself when VAT is on top), rounded;
- line_ex_vat = unit_ex_vat * qty, line_vat = line_ex_vat * vat, line_total = ex + vat;
- cost = line_ex_vat * (1 - discount% / 100) (vendor discount, settings), margin = ex - cost.
Every money value is ROUND_HALF_UP to 2 dp at the line; totals are sums of the rounded lines, so
they match a КП built from the same lines.

Headroom = НМЦ ex VAT - offer ex VAT. НМЦ without VAT is used as is; НМЦ with VAT is brought to
ex VAT by the offer's own VAT mix (nmc * offer_ex / offer_with_vat, i.e. / 1.22 for an all-22%
offer, unchanged for an all-exempt one). Unknown basis, unknown НМЦ or an incomplete offer ->
headroom None.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
STANDARD_VAT = Decimal("0.22")
ZERO = Decimal("0")

# Vendors with Latin store names that ship registry (VAT-exempt) software. Store vendor names in
# Cyrillic are Russian vendors and count as registry software too.
REGISTRY_VENDORS = frozenset(v.casefold() for v in (
    "Kaspersky", "Dr.Web", "PRO32", "BaseALT", "Postgres Professional", "Positive Technologies", "UserGate",
    "Content AI", "Ideco", "Astra", "Astra Linux", "Cyberprotect", "CryptoPro", "Yandex", "MyOffice", "R7-Office",
    "ViPNet", "InfoTeCS", "Smart-Soft", "Entensys",
))
_CYRILLIC = re.compile(r"[А-Яа-яЁё]")


def round2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def is_registry_vendor(vendor: str | None) -> bool:
    if not vendor:
        return False
    name = vendor.strip()
    return bool(_CYRILLIC.search(name)) or name.casefold() in REGISTRY_VENDORS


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
        return not self.on_request and self.price is not None and self.price >= 0


def vat_fraction(offer: Offer) -> tuple[Decimal, bool]:
    """(VAT fraction, inferred?) for an offer."""
    if offer.vat is not None:
        return offer.vat, False
    return (ZERO if is_registry_vendor(offer.vendor) else STANDARD_VAT), True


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


def price_line(qty: Decimal, offer: Offer, discount_pct: Decimal) -> PricedLine:
    if not offer.priced:
        raise ValueError(f"offer {offer.offer_id} has no price (on request or unknown)")
    vat, vat_inferred = vat_fraction(offer)
    includes = offer.price_includes_vat is not False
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

    def to_json(self) -> dict:
        def s(v: Decimal | None) -> str | None:
            return None if v is None else str(v)

        return {
            "is_estimate": True, "vat_basis": "ex_vat", "complete": self.complete,
            "offer_ex_vat": s(self.offer_ex_vat), "vat_total": s(self.vat_total),
            "offer_with_vat": s(self.offer_with_vat), "discount_pct": s(self.discount_pct),
            "cost_ex_vat": s(self.cost_ex_vat), "margin": s(self.margin), "margin_pct": s(self.margin_pct),
            "nmc_ex_vat": s(self.nmc_ex_vat), "headroom": s(self.headroom), "vat_inferred": self.vat_inferred,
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


def compute_margin(lines: Sequence[PricedLine], *, complete: bool, nmc: Decimal | None,
                   nmc_with_vat: bool | None) -> MarginResult:
    inferred = any(line.vat_inferred for line in lines)
    if not complete or not lines:
        return MarginResult(False, None, None, None, None, None, None, None, None, None, inferred, tuple(lines))
    ex = sum((line.line_ex_vat for line in lines), ZERO)
    vat = sum((line.line_vat for line in lines), ZERO)
    cost = sum((line.cost_ex_vat for line in lines), ZERO)
    margin = ex - cost
    nmc_ex = nmc_ex_vat(nmc, nmc_with_vat, ex, ex + vat)
    return MarginResult(
        complete=True, offer_ex_vat=ex, vat_total=vat, offer_with_vat=ex + vat, cost_ex_vat=cost, margin=margin,
        margin_pct=round2(margin * 100 / ex) if ex else None,
        discount_pct=round2((1 - cost / ex) * 100) if ex else None,
        nmc_ex_vat=nmc_ex, headroom=None if nmc_ex is None else nmc_ex - ex,
        vat_inferred=inferred, lines=tuple(lines),
    )
