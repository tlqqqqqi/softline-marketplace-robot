"""Script shortlist of store offers for one request line (the LLM picks from it).

Order: (a) exact article found in the text (sku_norm). Several offers can share one normalised key
(separator removal collapses articles; one article sits in several families/bands): a literal article match
wins, then the known vendor and the quantity band narrow the group; offers still tied are returned as
match='exact_ambiguous' with score < 1.0. (b) pg_trgm similarity on the offer name, prefiltered by the trigram
index (`name % :q`), within the vendor when one is known (hint or detected in the text), vendor-neutral
otherwise (offers of a store vendor named verbatim in the line join that pool with a bonus), then (c) a
quantity-band filter (min_qty..max_qty, or the seat count in the name: 'на 67 ПК').
Term and licence type agreement re-rank the trigram pool. Inactive offers are never returned; on-request rows
only on demand; on a score tie a priced offer ranks before an on-request one. Every query is LIMITed and runs
under a local statement timeout; inputs are length-capped.
"""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import asdict, dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.rules import (
    SeatNeed,
    band_fits,
    detect_vendor_slugs,
    extract_articles,
    fold_yo,
    license_type,
    seat_need,
    term_info,
)

POOL = 300  # trigram pool per query before re-ranking
EXACT_LIMIT = 100  # rows per exact-article query
VENDOR_LIMIT = 20  # vendor slugs from the fallback lookup
MAX_TEXT = 2000  # characters of a request line we look at
MAX_HINT = 200
TRGM_THRESHOLD = "0.05"  # pg_trgm.similarity_threshold for the `%` prefilter (long request vs short name)
STATEMENT_TIMEOUT = "5s"
AMBIGUOUS_SCORE = 0.95
NAMED_VENDOR_BONUS = 0.25  # the store vendor's own name stands in the line as a word ('Менеджер паролей Пассворк')
MIN_VENDOR_NAME = 3
NAMED_VENDOR_ROWS = 200  # vendor names found as substrings, before the whole-word check
FAMILY_PREFIX = 8  # an absent article's first characters name its family ('KL4863RA' + band letter + 'FR')
FAMILY_PREFIX_BONUS = 0.35
OUT_OF_BAND_LEAD = 0.15  # an offer outside the band stays only when it outscores every fitting one by this much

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
            "license_type, url, vendor_slug, raw->'seats' AS seats, coalesce(perpetual, false) AS perpetual")
_ACTIVE = "active"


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
    match: str  # 'article' | 'exact_ambiguous' | 'trgm'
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


def _candidate(row, score: float, match: str, need: SeatNeed | None) -> Candidate:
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


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _vendor_slugs(session: AsyncSession, item_text: str, vendor_hint: str | None) -> list[str]:
    slugs = detect_vendor_slugs(item_text, vendor_hint)
    hint = (vendor_hint or "").strip()
    if not slugs and hint:
        found = (await session.execute(text(
            "SELECT DISTINCT vendor_slug FROM catalog_skus WHERE vendor_slug IS NOT NULL "
            "AND (vendor ILIKE :v ESCAPE '\\' OR vendor_slug = :s) LIMIT :n"
        ), {"v": f"%{_escape_like(hint)}%", "s": hint.lower(), "n": VENDOR_LIMIT})).scalars().all()
        slugs = set(found)
    return sorted(slugs)


async def _named_vendor_slugs(session: AsyncSession, item_text: str) -> set[str]:
    """Store vendors whose own name stands in the line as a whole word.

    Many vendor names are ordinary words ('Актив', 'Box'), so these slugs only boost their offers and add
    them to the pool; unlike an alias or a hint they never restrict the search.
    """
    folded = fold_yo(item_text.lower())
    rows = (await session.execute(text(
        "SELECT DISTINCT vendor, vendor_slug FROM catalog_skus WHERE active AND vendor_slug IS NOT NULL "
        "AND length(vendor) >= :m AND strpos(:t, replace(lower(vendor), 'ё', 'е')) > 0 LIMIT :n"
    ), {"t": folded, "m": MIN_VENDOR_NAME, "n": NAMED_VENDOR_ROWS})).all()
    out = set()
    for vendor, slug in rows:
        name = fold_yo(vendor.lower().strip())
        if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", folded):
            out.add(slug)
    return out


_LOOKALIKE = str.maketrans("АВСЕНКМОРТХУ", "ABCEHKMOPTXY")


def _literal(sku: str, text_upper: str) -> bool:
    """The article as the store writes it appears verbatim in the request (case and Cyrillic look-alikes aside)."""
    sku = sku.strip().upper().translate(_LOOKALIKE)
    return bool(sku) and re.search(r"(?<![0-9A-Z])" + re.escape(sku) + r"(?![0-9A-Z])", text_upper) is not None


def _exact_candidates(rows, item_text: str, slugs: list[str], need: SeatNeed | None) -> list[Candidate]:
    """Resolve each normalised key to one offer, or flag the tie as ambiguous.

    Offers explicitly incompatible with the request (another known vendor, a band that does not cover the
    seats) are dropped, never restored: an emptied key leaves the line to the fuzzy search. Score 1.0 needs
    an unshared key or the store's literal article in the text; anything else is 'exact_ambiguous'.
    """
    text_upper = item_text.upper().translate(_LOOKALIKE)
    groups: dict[str, list] = {}
    for row in rows:
        groups.setdefault(row.sku_norm, []).append(row)
    out: list[Candidate] = []
    for _key, group in groups.items():
        cands = [_candidate(r, 1.0, "article", need) for r in group
                 if not (slugs and r.vendor_slug is not None and r.vendor_slug not in slugs)]
        cands = [c for c in cands if c.band_ok is not False]
        literal = [c for c in cands if _literal(c.sku, text_upper)]
        cands = literal or cands
        if len(cands) == 1 and (len(group) == 1 or literal):
            out.extend(cands)
        else:
            out.extend(dataclasses.replace(c, score=AMBIGUOUS_SCORE, match="exact_ambiguous") for c in cands)
    out.sort(key=_rank)
    return out


async def shortlist(session: AsyncSession, item_text: str, qty: float | int | None, vendor_hint: str | None = None,
                    limit: int = 20, *, include_on_request: bool = False) -> list[Candidate]:
    item_text = (item_text or "")[:MAX_TEXT]
    vendor_hint = vendor_hint[:MAX_HINT] if vendor_hint else vendor_hint
    # a savepoint scopes the local settings: released on success (then restored), rolled back on a timeout
    async with session.begin_nested():
        # pg_trgm registers its settings when the module loads in this backend: load it before reading one
        await session.execute(text("SELECT similarity('a', 'a')"))
        prev_timeout = (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()
        prev_threshold = (await session.execute(text(
            "SELECT current_setting('pg_trgm.similarity_threshold')"))).scalar_one()
        await session.execute(text("SELECT set_config('statement_timeout', :v, true), "
                                   "set_config('pg_trgm.similarity_threshold', :t, true)"),
                              {"v": STATEMENT_TIMEOUT, "t": TRGM_THRESHOLD})
        out = await _shortlist(session, item_text, qty, vendor_hint, limit, include_on_request)
        await session.execute(text("SELECT set_config('statement_timeout', :v, true), "
                                   "set_config('pg_trgm.similarity_threshold', :t, true)"),
                              {"v": prev_timeout, "t": prev_threshold})
    return out


async def _shortlist(session: AsyncSession, item_text: str, qty: float | int | None, vendor_hint: str | None,
                     limit: int, include_on_request: bool) -> list[Candidate]:
    need = seat_need(item_text, qty)
    term = term_info(item_text)
    want_type = license_type(item_text, default=None)
    visible = _ACTIVE if include_on_request else f"{_ACTIVE} AND NOT on_request"
    slugs = await _vendor_slugs(session, item_text, vendor_hint)

    out: list[Candidate] = []
    articles = extract_articles(item_text)
    prefixes: list[str] = []
    if articles:
        rows = (await session.execute(text(
            f"SELECT {_COLUMNS}, sku_norm FROM catalog_skus WHERE {visible} AND sku_norm = ANY(:a) "
            f"ORDER BY on_request, offer_id LIMIT :n"
        ), {"a": articles, "n": EXACT_LIMIT})).all()
        out.extend(_exact_candidates(rows, item_text, slugs, need))
        found = {r.sku_norm for r in rows}
        prefixes = sorted({a[:FAMILY_PREFIX] for a in articles if a not in found and len(a) > FAMILY_PREFIX
                           and _article_prefix(a[:FAMILY_PREFIX])})
    seen = {c.offer_id for c in out}

    query = normalize_query(item_text)
    where = visible + " AND name % :q" + (" AND vendor_slug = ANY(:v)" if slugs else "")
    rows = list((await session.execute(text(
        f"SELECT {_COLUMNS}, sku_norm, similarity(name, :q) AS sim FROM catalog_skus WHERE {where} "
        f"ORDER BY sim DESC, on_request, offer_id LIMIT :pool"
    ), {"q": query, "v": slugs, "pool": POOL})).all())
    named = await _named_vendor_slugs(session, item_text)
    if slugs:  # a hint or alias already restricts the search: only a named vendor inside it is boosted
        named &= set(slugs)
    extra = []
    if named:  # a short store name ('Пассворк') loses the trigram race to a long line: fetch its offers too
        extra.append(("vendor_slug = ANY(:v)", {"v": sorted(named)}))
    if prefixes:  # the article is absent, its family (other bands, other terms) may not be
        extra.append(("sku_norm LIKE ANY(:p)" + (" AND vendor_slug = ANY(:v)" if slugs else ""),
                      {"p": [f"{x}%" for x in prefixes], "v": slugs}))
    for cond, params in extra:
        pooled = {r.offer_id for r in rows}
        rows.extend(r for r in (await session.execute(text(
            f"SELECT {_COLUMNS}, sku_norm, similarity(name, :q) AS sim FROM catalog_skus WHERE {visible} "
            f"AND {cond} ORDER BY sim DESC, on_request, offer_id LIMIT :pool"
        ), {"q": query, "pool": POOL, **params})).all() if r.offer_id not in pooled)
    rows = [r for r in rows if r.offer_id not in seen]
    overlap = _weighted_overlap(_stems(query), [r.name for r in rows])
    pool: list[Candidate] = []
    related: set[str] = set()
    for row, ov in zip(rows, overlap, strict=True):
        score = 0.45 * float(row.sim) + 0.4 * ov + _attribute_bonus(row, want_type, term.months, term.perpetual)
        if row.vendor_slug in named:
            score += NAMED_VENDOR_BONUS
        if prefixes and any((row.sku_norm or "").startswith(x) for x in prefixes):
            score += FAMILY_PREFIX_BONUS
            related.add(row.offer_id)
        pool.append(_candidate(row, max(0.0, min(0.99, score)), "trgm", need))
    out.extend(_band_filtered(pool, related))
    return out[:limit]


def _article_prefix(prefix: str) -> bool:
    return any(c.isdigit() for c in prefix) and any(c.isalpha() for c in prefix)


def _band_filtered(pool: list[Candidate], related: set[str]) -> list[Candidate]:
    """Offers that miss the requested band stay (flagged band_ok=False) when nothing fits, when they belong to
    the family of an absent article, or when they clearly outscore every fitting offer: the right family sold only in
    smaller bands beats an unrelated fitting product, and the manager prices the big band by hand."""
    fitting = [c for c in pool if c.band_ok is not False]
    best = max((c.score for c in fitting), default=None)
    kept = [c for c in pool if c.band_ok is not False or best is None or c.offer_id in related
            or c.score > best + OUT_OF_BAND_LEAD]
    kept.sort(key=_rank)
    return kept


def _rank(c: Candidate) -> tuple:
    """Best score first; on a tie a priced offer before a price-on-request one."""
    return -c.score, c.on_request, c.offer_id
