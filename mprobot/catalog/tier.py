"""Out-of-band quantity tier: the right product, only its quantity band is missing from the price list.

Kaspersky-style articles encode family + band letter + term + type: KL4413RA + U + F (1 year; D = 2 years) + R
(renewal; E/S base, Q academic renewal, W cross-grade). A request for KL4413RAUFR (500-999 nodes) against a store
that sells KL4413RA*FR only up to 499 is not «нет в каталоге»: it is the same product in a band the price list
does not carry. Two rules pick the closest offer of the same family, term and licence type - the band nearest to
the requested quantity (the highest band when the quantity is above every band, the lowest when below):

- `out_of_band_pick` (before the model): the request carries such an article, the article itself is not in the
  shortlist, and no band of the same family/term/type covers the quantity;
- `tier_swap` (after the model): the model picked an offer whose only failed check is the quantity band; the
  same product (family and name) in the nearest band replaces it.

The pick is a verified match (not a manager check): C5 passes and the fit stays 5/5, but the price of a band the
list does not carry is a guess. So no automatic КП is issued at it: the КП checklist asks for `TIER_CONFIRM` on
that line (editable unit price) and the auto builder and issuer refuse with it until the manager sets the line's
price (`override_price`); a manager КП with the price set is issued as usual. The chosen shortlist entry
carries `TIER_KEY: True` (the match row has no flags column), which `is_tier_match` reads back.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from mprobot.catalog.rules import band_fits, extract_articles, seat_need, sku_norm
from mprobot.catalog.validate import OfferFacts, validate_pick

TIER_FLAG = "тир по количеству вне прайса - проверьте цену"
TIER_CONFIRM = "тир по количеству вне прайса - подтвердите цену"
TIER_KEY = "tier_out_of_band"
TIER_CONFIDENCE = 0.9
FAMILY_LEN = 8  # 'KL4413RA'
_BANDED_ARTICLE = re.compile(r"[A-Z]{2}\d{4}[A-Z]{5}")


@dataclass(frozen=True)
class TierPick:
    candidate: Mapping[str, Any]
    reason: str


def _facts(c: Mapping[str, Any]) -> OfferFacts:
    row = SimpleNamespace(**{k: c.get(k) for k in ("license_type", "term_months", "min_qty", "max_qty", "name",
                                                   "seats", "perpetual")}, raw=c.get("raw") or {})
    return OfferFacts.from_row(row)


def _band(c: Mapping[str, Any]) -> tuple[int, int] | None:
    lo, hi = c.get("min_qty"), c.get("max_qty")
    if c.get("seats") or (lo is None and hi is None):
        return None
    return int(lo or 0), int(hi) if hi is not None else 10 ** 9


def _distance(band: tuple[int, int], lo: int, hi: int) -> int:
    if lo > band[1]:
        return lo - band[1]
    if hi < band[0]:
        return band[0] - hi
    return 0


def _band_text(c: Mapping[str, Any]) -> str:
    return f"{c.get('min_qty')}-{c.get('max_qty')}"


def _nearest(item_text: str, qty: Any, group: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The nearest band offer of `group`, or None when one already covers the need (or nothing is banded).

    Only offers whose other checks (licence type, term, audience) pass qualify."""
    need = seat_need(item_text, None if qty is None else float(qty))
    if need is None:
        return None
    banded = [(c, b) for c in group if (b := _band(c)) is not None]
    if not banded or any(band_fits(None, c.get("min_qty"), c.get("max_qty"), need) for c, _b in banded):
        return None
    ok = [(c, b) for c, b in banded if _other_checks_pass(item_text, qty, c)]
    if not ok:
        return None
    # nearest band; on a tie the bigger band, then a priced offer
    ok.sort(key=lambda cb: (_distance(cb[1], need.lo, need.hi), -cb[1][1], bool(cb[0].get("on_request")),
                            str(cb[0].get("offer_id"))))
    return ok[0][0]


def _other_checks_pass(item_text: str, qty: Any, c: Mapping[str, Any]) -> bool:
    v = validate_pick(item_text, None if qty is None else float(qty), _facts(c))
    return all(chk.verdict == "pass" for name, chk in v.checks.items() if name != "quantity")


def out_of_band_pick(item_text: str, qty: Any, candidates: Sequence[Mapping[str, Any]]) -> TierPick | None:
    """A banded article in the request that the shortlist lacks, while its family/term/type is sold in other bands."""
    norms = {sku_norm(str(c.get("sku") or "")) for c in candidates}
    for article in extract_articles(item_text):
        if not _BANDED_ARTICLE.fullmatch(article) or article in norms:
            continue
        family, variant = article[:FAMILY_LEN], article[FAMILY_LEN + 1:]
        group = [c for c in candidates
                 if (n := sku_norm(str(c.get("sku") or ""))) and len(n) == len(article)
                 and n[:FAMILY_LEN] == family and n[FAMILY_LEN + 1:] == variant]
        best = _nearest(item_text, qty, group)
        if best is not None:
            return TierPick(best, f"артикул {article} в прайсе отсутствует, взята ближайшая по количеству позиция "
                                  f"{best.get('sku')} (диапазон {_band_text(best)}): {TIER_FLAG}")
    return None


def tier_swap(item_text: str, qty: Any, picked: Mapping[str, Any],
              candidates: Sequence[Mapping[str, Any]]) -> TierPick | None:
    """The model's pick fails only on the quantity band: the same product in the nearest band, or None."""
    v = validate_pick(item_text, None if qty is None else float(qty), _facts(picked))
    if v.checks["quantity"].verdict != "fail" or not _other_checks_pass(item_text, qty, picked):
        return None
    group = [c for c in candidates
             if c.get("family") == picked.get("family") and c.get("name") == picked.get("name")
             and c.get("license_type") == picked.get("license_type")
             and c.get("term_months") == picked.get("term_months")]
    best = _nearest(item_text, qty, group)
    if best is None:
        return None
    return TierPick(best, f"количество вне диапазонов прайса, взята ближайшая позиция {best.get('sku')} "
                          f"(диапазон {_band_text(best)}): {TIER_FLAG}")


def is_tier_match(offer_id: str | None, shortlist: Any) -> bool:
    """Was this match made by the out-of-band tier rule (the chosen shortlist entry is marked)?"""
    if not offer_id or not isinstance(shortlist, list):
        return False
    return any(isinstance(c, dict) and str(c.get("offer_id")) == str(offer_id) and c.get(TIER_KEY)
               for c in shortlist)


def tier_unconfirmed(match: Any, offer_id: str | None, override_price: Any) -> bool:
    """A line priced from an out-of-band tier whose price the manager has not set yet (`override_price` None)."""
    return (match is not None and override_price is None and offer_id is not None
            and str(match.offer_id) == str(offer_id) and is_tier_match(match.offer_id, match.shortlist))
