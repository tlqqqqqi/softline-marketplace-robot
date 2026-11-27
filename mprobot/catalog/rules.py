"""Text rules shared by the loader, the shortlist and the validator.

Everything here is deterministic and works on both store offer names and buyer request lines:
article normalisation, licence term, licence type, seat band and vendor detection.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Cyrillic look-alikes that appear inside store articles (e.g. 'СBSS1...', 'TLPT00Х86...').
_LOOKALIKE = str.maketrans("АВСЕНКМОРТХУ", "ABCEHKMOPTXY")
_SEPARATORS = re.compile(r"[\s\-‐‑‒–—_./]+")


def sku_norm(sku: str) -> str:
    """Upper case, Cyrillic look-alikes to Latin, spaces/dashes/underscores/dots/slashes removed."""
    return _SEPARATORS.sub("", sku.strip().upper().translate(_LOOKALIKE))


# --- term ---------------------------------------------------------------------------------------

_NUM_WORDS = {"один": 1, "одного": 1, "одну": 1, "два": 2, "двух": 2, "три": 3, "трех": 3, "трёх": 3,
              "четыре": 4, "пять": 5}
_NUM = r"(\d{1,3}|" + "|".join(_NUM_WORDS) + r")"
_MONTHS_RE = re.compile(_NUM + r"\s*(?:-?\s*)(?:мес\b|мес\.|месяц\w*)", re.I)
_YEARS_RE = re.compile(_NUM + r"\s*(?:-?\s*)(?:год\w*|лет\b)", re.I)
_BARE_YEAR_RE = re.compile(r"\bна\s+год\b", re.I)
_PERPETUAL_RE = re.compile(r"бессрочн|perpetual|срок действия исключительного права", re.I)


@dataclass(frozen=True)
class TermInfo:
    months: int | None  # first explicit duration found; None = not stated
    perpetual: bool  # the right itself is perpetual (a stated term then means updates/support)
    at: int | None = field(default=None, compare=False)  # where that duration starts in the text


def _num(token: str) -> int:
    return int(token) if token.isdigit() else _NUM_WORDS[token.lower()]


def term_info(text: str) -> TermInfo:
    found: list[tuple[int, int]] = []  # (position, months)
    for m in _MONTHS_RE.finditer(text):
        found.append((m.start(), _num(m.group(1))))
    for m in _YEARS_RE.finditer(text):
        n = _num(m.group(1))
        if n <= 10:  # '2021 год' is a version, not a term
            found.append((m.start(), 12 * n))
    for m in _BARE_YEAR_RE.finditer(text):
        found.append((m.start(), 12))
    first = min(found) if found else None
    return TermInfo(months=first[1] if first else None, perpetual=bool(_PERPETUAL_RE.search(text)),
                    at=first[0] if first else None)


# --- licence type ---------------------------------------------------------------------------------

LICENSE_TYPES = ("new", "renewal", "upgrade", "support", "subscription")

_TYPE_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("renewal", re.compile(r"продлен|продлит|renewal|\bпродл\b", re.I)),
    ("upgrade", re.compile(r"cross-?grade|кросс-?грейд|upgrade|апгрейд|переход с|миграци", re.I)),
    ("support", re.compile(r"техническ\w*\s+поддержк|техподдержк|сопровожден|support|поддержк\w* стандартн", re.I)),
    ("subscription", re.compile(r"подписк|subscription|доступ\w* к сервис|предоставлени\w* доступа|\bтариф", re.I)),
    ("new", re.compile(r"бессрочн|базов|\bnew\b|нов\w+ лиценз|\bbase\b|первичн", re.I)),
)


def fold_yo(text: str) -> str:
    """'ё' -> 'е' so 'продлённая' and 'продленная' classify alike."""
    return text.replace("ё", "е").replace("Ё", "Е")


def license_type(text: str, *, default: str | None = "new") -> str | None:
    """First matching rule in priority order: renewal > upgrade > support > subscription > new.

    Store offers default to 'new' (a series titled just 'Лицензия' is a new licence by omission);
    request lines pass default=None, because buyers rarely say 'new'.
    """
    text = fold_yo(text)
    for kind, rx in _TYPE_RULES:
        if rx.search(text):
            return kind
    return default


# --- seats ----------------------------------------------------------------------------------------

_SEAT_UNITS = (r"пк\b|рабоч\w*\s+мест\w*|рабоч\w*\s+станц\w*|пользовател\w*|узел\b|узл\w*|устройств\w*|"
               r"учетн\w*\s+запис\w*|учётн\w*\s+запис\w*|сотрудник\w*|хост\w*|компьютер\w*|"
               r"ящик\w*|почтов\w*\s+ящик\w*|users?\b|devices?\b|nodes?\b|seats?\b")
_SEAT_RE = re.compile(r"(?<![\d.,])(\d{1,6})(?:\s*[-–]\s*(\d{1,6}))?\s*(?:шт\.?\s*)?(?:" + _SEAT_UNITS + ")", re.I)
_BEFORE_SEAT_EXCLUDE = re.compile(r"(?:до|свыше|более|от)\s*$", re.I)


def seat_band(text: str, *, keep_single: bool = False) -> tuple[int, int] | None:
    """Seat count stated in a name or request: 'на 67 ПК' -> (67, 67), 'на 5-9 ПК' -> (5, 9).

    In an offer name a count of 1 is a per-unit price ('на 1 учетную запись'), not a band, and gives None;
    `keep_single=True` (request lines) returns it as (1, 1).
    """
    for m in _SEAT_RE.finditer(text):
        if _BEFORE_SEAT_EXCLUDE.search(text[max(0, m.start() - 8):m.start()]):
            continue
        lo = int(m.group(1))
        hi = int(m.group(2)) if m.group(2) else lo
        if hi < lo:
            continue
        if lo == hi == 1 and not keep_single:
            continue
        return lo, hi
    return None


# --- articles -------------------------------------------------------------------------------------

_ARTICLE_RE = re.compile(r"(?<![\w+])\+?[A-Za-z0-9][A-Za-z0-9\-_.]{4,}[A-Za-z0-9]")
_ASCII_TOKEN = re.compile(r"\+?[A-Za-z0-9][A-Za-z0-9\-_.]*")


def _article_like(norm: str) -> bool:
    if len(norm) < 6 or norm.startswith("STOREID"):
        return False
    has_digit = any(c.isdigit() for c in norm)
    has_alpha = any(c.isalpha() for c in norm)
    if not has_digit or (not has_alpha and not norm.startswith("+")):
        return False
    return not re.fullmatch(r"\d+[A-Z]?", norm)  # plain numbers, '2021'


def extract_articles(text: str) -> list[str]:
    """Normalised article-like tokens in a request line (Latin letters AND digits, >= 6 chars).

    Covers Kaspersky KL4210RASDQ, Dr.Web LBW-..., PRO32-..., REDOS-..., Astra OS2001X86..., '+0257017', and
    articles a buyer typed with spaces ('lbw bc-12m-67-b3': runs of up to 4 adjacent ASCII tokens are joined).
    Synthetic STORE-ID-... articles never appear in buyer texts and are not looked for. Over-generation is
    harmless: the caller matches these exactly against `sku_norm`.
    """
    out: list[str] = []

    def add(token: str) -> None:
        norm = sku_norm(token.strip(".-_"))
        if _article_like(norm) and norm not in out:
            out.append(norm)

    for m in _ARTICLE_RE.finditer(text):
        add(m.group(0))
    words = text.split()
    for i in range(len(words)):
        run = []
        for w in words[i:i + 4]:
            w = w.strip(",;:()«»\"")
            if not _ASCII_TOKEN.fullmatch(w):
                break
            run.append(w)
            if len(run) > 1:
                add("".join(run))
    return out


# --- vendors --------------------------------------------------------------------------------------

# store vendor_slug -> words that name it in a request line or a classify vendor hint
VENDOR_ALIASES: dict[str, tuple[str, ...]] = {
    "astralinux": (r"астра\b", r"astra", r"гк астра", r"группа астра", r"\bald pro", r"termidesk", r"brest"),
    "contentai": (r"content ?ai", r"abbyy", r"finereader", r"contentreader", r"lingvo"),
    "kripto-pro": (r"крипто ?про", r"cryptopro", r"crypto pro"),
    "cyberprotect": (r"киберпротект", r"cyber ?protect", r"кибер ?бэкап", r"cyber ?backup"),
    "drweb": (r"dr\.? ?web", r"доктор ?веб"),
    "kaspersky": (r"kaspersky", r"касперск", r"\bkes\b"),
    "pro32": (r"pro32",),
    "entensys": (r"usergate", r"юзергейт"),
    "yandex": (r"яндекс", r"yandex"),
    "basealt": (r"базальт", r"basealt", r"\bальт\b", r"\balt (?:linux|сп|рабочая|сервер)"),
    "positive-technologies": (r"positive", r"позитив", r"maxpatrol", r"xspider", r"\bpt\b"),
    "redsoft": (r"ред ?софт", r"red ?soft", r"ред ?ос", r"red ?os"),
}
_VENDOR_RX = {slug: re.compile("|".join(words), re.I) for slug, words in VENDOR_ALIASES.items()}


def detect_vendor_slugs(text: str, hint: str | None = None) -> set[str]:
    """Store vendor slugs named by the hint (preferred) or, failing that, by the request text."""
    if hint:
        by_hint = {slug for slug, rx in _VENDOR_RX.items() if rx.search(hint)}
        if by_hint:
            return by_hint
    return {slug for slug, rx in _VENDOR_RX.items() if rx.search(text)}


# --- quantity band --------------------------------------------------------------------------------

@dataclass(frozen=True)
class SeatNeed:
    """Seats the buyer needs, as an interval ('150-249 узлов' stays 150..249).

    `stated` = the count is written in the line text; otherwise it comes from the line quantity, which may
    be a number of packages rather than seats.
    """
    lo: int
    hi: int
    stated: bool

    def __str__(self) -> str:
        return str(self.lo) if self.lo == self.hi else f"{self.lo}-{self.hi}"


def seat_need(item_text: str, qty: float | int | None) -> SeatNeed | None:
    """A seat count stated in the line ('на 67 рабочих мест') beats the line quantity.

    An explicit single seat ('на 1 узел') says the line is counted in seats: the need is the line quantity
    (1 when absent), stated, so a package offer is compared with it instead of left undecided.
    """
    band = seat_band(item_text, keep_single=True)
    if band == (1, 1):
        n = int(qty) if qty is not None and float(qty) == int(qty) and qty > 0 else 1
        return SeatNeed(n, n, stated=True)
    if band:
        return SeatNeed(band[0], band[1], stated=True)
    if qty is None:
        return None
    if float(qty) == int(qty) and qty > 0:
        return SeatNeed(int(qty), int(qty), stated=False)
    return None


def band_fits(seats: tuple[int, int] | list[int] | None, min_qty: int | None, max_qty: int | None,
              need: SeatNeed | None) -> bool | None:
    """Does an offer cover the whole requested interval? None = cannot tell.

    Package offers carry the package size in the name ('на 67 ПК', priced per package, max_qty often 1):
    only a seat count stated in the request is compared with it, never the order quantity. Band offers carry
    min_qty..max_qty (priced per seat) and must cover need.lo..need.hi.
    """
    if need is None:
        return None
    if seats:
        if not need.stated:
            return None
        lo, hi = seats
        return lo <= need.lo and need.hi <= hi
    if min_qty is None and max_qty is None:
        return None
    return (min_qty or 0) <= need.lo and need.hi <= (max_qty if max_qty is not None else need.hi)
