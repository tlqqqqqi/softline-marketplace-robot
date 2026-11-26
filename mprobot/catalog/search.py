"""Script shortlist of store offers for one request line (the LLM picks from it).

Order: (a) exact article found in the text (sku_norm), (b) pg_trgm similarity on the offer name within the
vendor when one is known (hint or detected in the text), vendor-neutral otherwise, then (c) a quantity-band
filter (min_qty..max_qty, or the seat count in the name: 'на 67 ПК', '112 пользователей'). Term and licence
type agreement re-rank the trigram pool. Inactive offers are never returned; on-request rows only on demand.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.rules import (
    band_fits,
    detect_vendor_slugs,
    extract_articles,
    license_type,
    requested_seats,
    term_info,
)

POOL = 300  # trigram pool per query before re-ranking

# request wording -> store wording (applied to the query only)
_EXPANSIONS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"\bplus\b", re.I), "плюс"),
    (re.compile(r"\bstandart\b", re.I), "standard"),
    (re.compile(r"\bцу\b", re.I), "центр управления"),
    (re.compile(r"\bkes\b", re.I), "kaspersky endpoint security"),
    (re.compile(r"\bос\b", re.I), "операционная система"),
    (re.compile(r"[«»\"“”()]"), " "),
    (re.compile(r"\s[–—-]\s"), " "),
)

_COLUMNS = ("offer_id, sku, name, vendor, family, price, vat, min_qty, max_qty, on_request, term_months, "
            "license_type, url, raw->'seats' AS seats, coalesce((raw->>'perpetual')::boolean, false) AS perpetual")
_ACTIVE = "coalesce(raw->>'inactive', 'false') <> 'true'"


@dataclass(frozen=True)
class Candidate:
    offer_id: str
    sku: str
    name: str
    vendor: str | None
    family: str | None
    price: Decimal | None
    vat: Decimal | None
    min_qty: int | None
    max_qty: int | None
    seats: tuple[int, int] | None  # seat count stated in the name (package offers)
    term_months: int | None
    perpetual: bool
    license_type: str | None
    on_request: bool
    url: str | None
    score: float  # 0..1; 1.0 = exact article
    match: str  # 'article' | 'trgm'
    band_ok: bool | None  # does the offer cover the requested seats (None = cannot tell)

    @property
    def qty_band(self) -> str:
        if self.seats:
            lo, hi = self.seats
            return f"{lo} seats" if lo == hi else f"{lo}-{hi} seats"
        if self.min_qty is None and self.max_qty is None:
            return ""
        return f"{self.min_qty or ''}-{self.max_qty or ''}"

    def as_prompt_dict(self) -> dict:
        """JSON-safe view for the SKU picker prompt (money and VAT as strings)."""
        d = asdict(self)
        d.pop("seats")
        d["price"] = None if self.price is None else f"{self.price:.2f}"
        d["vat"] = None if self.vat is None else format(self.vat.normalize(), "f")
        d["qty_band"] = self.qty_band
        d["score"] = round(self.score, 3)
        return d


def normalize_query(item_text: str) -> str:
    q = item_text
    for rx, repl in _EXPANSIONS:
        q = rx.sub(repl, q)
    return " ".join(q.lower().split())


def _candidate(row, score: float, match: str, need: int | None) -> Candidate:
    seats = tuple(row.seats) if row.seats else None
    return Candidate(
        offer_id=row.offer_id, sku=row.sku, name=row.name, vendor=row.vendor, family=row.family,
        price=row.price, vat=row.vat, min_qty=row.min_qty, max_qty=row.max_qty, seats=seats,
        term_months=row.term_months, perpetual=row.perpetual, license_type=row.license_type,
        on_request=row.on_request, url=row.url, score=score, match=match,
        band_ok=band_fits(seats, row.min_qty, row.max_qty, need),
    )


_WORD_RE = re.compile(r"[0-9a-zа-яё+]+", re.I)
_STOP = {"для", "на", "по", "при", "без", "или", "and", "the", "for", "срок", "лицензия", "лицензии", "право",
         "использования", "программного", "обеспечения", "года", "год", "мес", "месяцев", "месяца"}


def _stems(text_: str) -> set[str]:
    """Crude Russian/English stems: first 6 letters of each content word, numbers kept whole."""
    out = set()
    for w in _WORD_RE.findall(text_.lower()):
        if w in _STOP or (len(w) < 3 and not w.isdigit()):
            continue
        out.add(w if w.isdigit() else w[:6])
    return out


def _weighted_overlap(query_stems: set[str], names: list[str]) -> list[float]:
    """Share of the query's discriminating words found in each name, IDF-weighted over the pool."""
    name_stems = [_stems(n) for n in names]
    n = len(names) or 1
    df = {w: sum(1 for st in name_stems if w in st) for w in query_stems}
    weight = {w: math.log(1 + n / d) for w, d in df.items() if d}
    total = sum(weight.values()) or 1.0
    return [sum(wt for w, wt in weight.items() if w in st) / total for st in name_stems]


def _attribute_bonus(row, want_type: str | None, want_term: int | None, want_perpetual: bool) -> float:
    bonus = 0.0
    if want_type is not None and row.license_type is not None:
        bonus += 0.1 if row.license_type == want_type else -0.15
    if want_term is not None:
        if row.term_months == want_term:
            bonus += 0.1
        elif row.term_months is not None:
            bonus -= 0.1
    elif want_perpetual:
        bonus += 0.1 if row.perpetual else -0.05
    return bonus


async def _vendor_slugs(session: AsyncSession, item_text: str, vendor_hint: str | None) -> list[str]:
    slugs = detect_vendor_slugs(item_text, vendor_hint)
    if not slugs and vendor_hint:
        found = (await session.execute(text(
            "SELECT DISTINCT raw->>'vendor_slug' FROM catalog_skus WHERE vendor ILIKE :v OR raw->>'vendor_slug' = :s"
        ), {"v": f"%{vendor_hint.strip()}%", "s": vendor_hint.strip().lower()})).scalars().all()
        slugs = {s for s in found if s}
    return sorted(slugs)


async def shortlist(session: AsyncSession, item_text: str, qty: float | int | None, vendor_hint: str | None = None,
                    limit: int = 20, *, include_on_request: bool = False) -> list[Candidate]:
    need = requested_seats(item_text, qty)
    term = term_info(item_text)
    want_type = license_type(item_text, default=None)
    visible = _ACTIVE if include_on_request else f"{_ACTIVE} AND NOT on_request"

    out: list[Candidate] = []
    seen: set[str] = set()

    articles = extract_articles(item_text)
    if articles:
        rows = (await session.execute(text(
            f"SELECT {_COLUMNS} FROM catalog_skus WHERE {visible} AND sku_norm = ANY(:a) ORDER BY offer_id"
        ), {"a": articles})).all()
        for row in rows:
            out.append(_candidate(row, 1.0, "article", need))
            seen.add(row.offer_id)

    query = normalize_query(item_text)
    slugs = await _vendor_slugs(session, item_text, vendor_hint)
    where = visible + (" AND raw->>'vendor_slug' = ANY(:v)" if slugs else "")
    rows = (await session.execute(text(
        f"SELECT {_COLUMNS}, similarity(name, :q) AS sim FROM catalog_skus WHERE {where} "
        f"ORDER BY sim DESC, offer_id LIMIT :pool"
    ), {"q": query, "v": slugs, "pool": POOL})).all()

    rows = [r for r in rows if r.offer_id not in seen]
    overlap = _weighted_overlap(_stems(query), [r.name for r in rows])
    pool: list[Candidate] = []
    for row, ov in zip(rows, overlap, strict=True):
        score = 0.45 * float(row.sim) + 0.4 * ov + _attribute_bonus(row, want_type, term.months, term.perpetual)
        pool.append(_candidate(row, max(0.0, min(0.99, score)), "trgm", need))
    fitting = [c for c in pool if c.band_ok is not False]
    pool = fitting or pool  # nothing fits the band: show the closest anyway, flagged band_ok=False
    pool.sort(key=lambda c: (-c.score, c.offer_id))
    out.extend(pool)
    return out[:limit]
