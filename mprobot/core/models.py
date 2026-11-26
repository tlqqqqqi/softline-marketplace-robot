"""Pure domain models shared by every lane. Stdlib only: no sqlalchemy, no httpx.

`LotCandidate` is the one normalised record every platform plugin emits. Rules:

- unknown is None, never guessed (an empty string is not "unknown");
- every datetime is tz-aware and stored as UTC (a naive one is a plugin bug and fails here);
- money and quantities are Decimal, never float;
- `evidence` maps a field name to the source quote it was extracted from.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

# Opaque, JSON-serialisable per-platform cursor. The runner persists the value a page carries
# (`SourcePage.next_cursor`) in the same transaction as that page's lots; `{}` = from scratch.
SourceCursor = dict

EVIDENCE_SOURCES = frozenset({"listing", "card", "attachment", "llm", "manual"})


def to_utc(name: str, value: datetime | None) -> datetime | None:
    """Reject naive datetimes, convert aware ones to UTC."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime, got {type(value).__name__}")
    if value.utcoffset() is None:
        raise ValueError(f"{name} must be tz-aware (UTC); got naive datetime")
    return value.astimezone(UTC)


def _check_decimal(name: str, value: object) -> None:
    if value is not None and not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal or None, got {type(value).__name__}")


@dataclass(frozen=True)
class Evidence:
    """Where one extracted value came from.

    `source`: listing | card | attachment | llm | manual. `url` None means the lot's own URL.
    `captured_at` None means "stamped by the runner at persist time".
    """

    quote: str
    source: str = "listing"
    url: str | None = None
    captured_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.source not in EVIDENCE_SOURCES:
            raise ValueError(f"evidence source {self.source!r} not in {sorted(EVIDENCE_SOURCES)}")
        object.__setattr__(self, "captured_at", to_utc("captured_at", self.captured_at))

    def to_json(self) -> dict[str, Any]:
        return {
            "quote": self.quote,
            "source": self.source,
            "url": self.url,
            "captured_at": self.captured_at.isoformat() if self.captured_at else None,
        }


@dataclass(frozen=True)
class LotItem:
    """One requested position of a lot. `qty`/`unit_price` None = not disclosed."""

    name: str
    qty: Decimal | None = None
    unit: str | None = None
    unit_price: Decimal | None = None
    okpd2: str | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("LotItem.name must be non-empty")
        _check_decimal("LotItem.qty", self.qty)
        _check_decimal("LotItem.unit_price", self.unit_price)


@dataclass(frozen=True)
class DocRef:
    """An attached document, as a reference (name + download URL)."""

    name: str
    url: str
    size_hint: int | None = None


@dataclass(frozen=True)
class LotCandidate:
    """Normalised lot. Listing-only platforms fill what the listing has; `fetch_card` enriches."""

    platform: str
    external_id: str
    url: str
    title: str
    customer_name: str | None = None
    customer_inn: str | None = None
    region: str | None = None
    nmc: Decimal | None = None
    nmc_with_vat: bool | None = None  # True = НМЦ includes VAT, False = without, None = unknown
    currency: str = "RUB"
    published_at: datetime | None = None
    kp_deadline: datetime | None = None
    procedure_type: str | None = None  # raw platform text, e.g. «Запрос КП»
    msp_only: bool | None = None
    items: tuple[LotItem, ...] = ()
    payment_text: str | None = None
    contract_text: str | None = None
    requirements_text: str | None = None
    delivery_text: str | None = None
    kp_validity_text: str | None = None
    docs: tuple[DocRef, ...] = ()
    raw: dict = field(default_factory=dict)
    evidence: dict[str, Evidence] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("platform", "external_id", "url"):
            if not getattr(self, name):
                raise ValueError(f"LotCandidate.{name} must be non-empty")
        for name in ("published_at", "kp_deadline"):
            object.__setattr__(self, name, to_utc(name, getattr(self, name)))
        _check_decimal("LotCandidate.nmc", self.nmc)
        items = tuple(self.items)
        docs = tuple(self.docs)
        for item in items:
            if not isinstance(item, LotItem):
                raise TypeError("LotCandidate.items must hold LotItem")
        object.__setattr__(self, "items", items)
        object.__setattr__(self, "docs", docs)
        if not isinstance(self.raw, dict):
            raise TypeError("LotCandidate.raw must be a dict")
        evidence = {
            key: value if isinstance(value, Evidence) else Evidence(quote=str(value))
            for key, value in self.evidence.items()
        }
        object.__setattr__(self, "evidence", evidence)


# Fields whose change means "the lot changed": re-run the affected stages, mark the КП stale.
# raw and evidence are excluded on purpose (capture times and markup noise change every run),
# url too (some platforms rotate tracking parameters).
MATERIAL_FIELDS = (
    "title", "customer_name", "customer_inn", "region", "nmc", "nmc_with_vat", "currency",
    "published_at", "kp_deadline", "procedure_type", "msp_only", "items", "payment_text",
    "contract_text", "requirements_text", "delivery_text", "kp_validity_text", "docs",
)


def _canon(value: Any) -> Any:
    if isinstance(value, Decimal):
        # normalise 100.0 and 100.00 to one form without exponent notation
        return format(value.normalize(), "f")
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, LotItem):
        return [_canon(value.name), _canon(value.qty), value.unit, _canon(value.unit_price), value.okpd2]
    if isinstance(value, DocRef):
        return [value.name, value.url]
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    return value


def content_hash(lot: LotCandidate) -> str:
    """sha256 over the material fields, stable across runs and Decimal spellings."""
    payload = {name: _canon(getattr(lot, name)) for name in MATERIAL_FIELDS}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class SourcePage:
    """One raw page fetched by `iter_pages`, not yet parsed.

    `next_cursor`: the cursor to persist once THIS page's lots are committed (same transaction).
    None = leave the stored cursor as is.
    """

    payload: bytes
    page_number: int
    next_cursor: SourceCursor | None = None
    url: str | None = None


@dataclass
class ProbeResult:
    """Result of a platform reachability probe."""

    ok: bool
    detail: str
