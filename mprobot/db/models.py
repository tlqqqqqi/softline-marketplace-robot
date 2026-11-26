"""SQLAlchemy 2 models for every table. Integrator-owned: lanes ask for changes, never edit.

Conventions: money numeric(14,2); quantities numeric(14,3); time timestamptz (UTC); statuses are
text + CHECK, never native enums; jsonb for raw/evidence/criteria.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from mprobot.core.stages import LOT_STAGES
from mprobot.db.base import Base

Money = Numeric(14, 2)
Qty = Numeric(14, 3)
TS = DateTime(timezone=True)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _pk() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(), primary_key=True)


def _created() -> Mapped[datetime]:
    return mapped_column(TS, nullable=False, server_default=func.now())


TRANSPORTS = ("direct", "ru", "gov")
RUN_STATUSES = ("running", "ok", "partial", "failed")
KP_STATUSES = ("none", "pending", "ready", "stale", "failed")
DEAL_STATUSES = ("new", "viewed", "submitted", "dismissed")
QUOTE_STATUSES = ("draft", "issued", "stale", "superseded")
QUOTE_SOURCES = ("auto", "manager")
VAT_MODES = ("included", "on_top", "exempt", "unknown")
KP_KINDS = ("docx", "pdf")
CHANNELS = ("telegram", "email")
NOTIFY_STATUSES = ("pending", "sent", "failed")
MATCH_METHODS = ("article", "trgm", "llm", "fallback", "manual")


class Platform(Base):
    __tablename__ = "platforms"
    __table_args__ = (CheckConstraint(_in("transport", TRANSPORTS), name="transport"),)

    id: Mapped[int] = _pk()
    name: Mapped[str] = mapped_column(Text, unique=True)  # == SourceDescriptor.id
    title: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    transport: Mapped[str] = mapped_column(Text)
    cursor: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    last_run_at: Mapped[datetime | None] = mapped_column(TS)
    last_ok_at: Mapped[datetime | None] = mapped_column(TS)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_error_at: Mapped[datetime | None] = mapped_column(TS)
    created_at: Mapped[datetime] = _created()


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (CheckConstraint(_in("status", RUN_STATUSES), name="status"),)

    id: Mapped[int] = _pk()
    platform: Mapped[str] = mapped_column(Text, ForeignKey("platforms.name", ondelete="CASCADE"), index=True)
    started_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(TS)
    status: Mapped[str] = mapped_column(Text, server_default=text("'running'"))
    pages: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    found: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    new: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    changed: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    errors: Mapped[int] = mapped_column(Integer, server_default=text("0"))  # row parse errors + page failures
    # the failed rows themselves (capped), so a `partial` run shows what was lost: [{"page", "error"}]
    error_rows: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class Lot(Base):
    __tablename__ = "lots"
    __table_args__ = (
        UniqueConstraint("platform", "external_id", name="uq_lots_platform_external_id"),
        CheckConstraint(_in("stage", LOT_STAGES), name="stage"),
        CheckConstraint("stage <> 'excluded' OR excluded_reason IS NOT NULL", name="excluded_has_reason"),
        Index("ix_lots_stage", "stage"),
        Index("ix_lots_kp_deadline", "kp_deadline"),
    )

    id: Mapped[int] = _pk()
    platform: Mapped[str] = mapped_column(Text, ForeignKey("platforms.name", ondelete="CASCADE"))
    external_id: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    customer_name: Mapped[str | None] = mapped_column(Text)
    customer_inn: Mapped[str | None] = mapped_column(String(12))
    region: Mapped[str | None] = mapped_column(Text)
    nmc: Mapped[Decimal | None] = mapped_column(Money)
    nmc_with_vat: Mapped[bool | None] = mapped_column(Boolean)
    currency: Mapped[str | None] = mapped_column(String(3))  # None = not stated
    published_at: Mapped[datetime | None] = mapped_column(TS)
    kp_deadline: Mapped[datetime | None] = mapped_column(TS)
    procedure_type: Mapped[str | None] = mapped_column(Text)
    msp_only: Mapped[bool | None] = mapped_column(Boolean)
    payment_text: Mapped[str | None] = mapped_column(Text)
    contract_text: Mapped[str | None] = mapped_column(Text)
    requirements_text: Mapped[str | None] = mapped_column(Text)
    delivery_text: Mapped[str | None] = mapped_column(Text)
    kp_validity_text: Mapped[str | None] = mapped_column(Text)
    docs: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    raw: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    # {field: {quote, source, url, captured_at, extractor}}
    evidence: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    content_hash: Mapped[str] = mapped_column(String(64))
    stage: Mapped[str] = mapped_column(Text, server_default=text("'collected'"))
    stage_updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    stage_error: Mapped[str | None] = mapped_column(Text)
    stage_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # Hard exclusion lives here, apart from the fit threshold (deals.met vs settings): changing the
    # threshold never touches these. hard_checks = {"H1": "pass"|"fail"|"unknown", ...}
    hard_checks: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    excluded_reason: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    changed_at: Mapped[datetime | None] = mapped_column(TS)


class LotItem(Base):
    __tablename__ = "lot_items"
    __table_args__ = (UniqueConstraint("lot_id", "position", name="uq_lot_items_lot_id_position"),)

    id: Mapped[int] = _pk()
    lot_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("lots.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)  # 0-based order in the lot
    name: Mapped[str] = mapped_column(Text)
    qty: Mapped[Decimal | None] = mapped_column(Qty)
    unit: Mapped[str | None] = mapped_column(Text)
    unit_price: Mapped[Decimal | None] = mapped_column(Money)
    okpd2: Mapped[str | None] = mapped_column(Text)


class LlmCall(Base):
    __tablename__ = "llm_calls"
    __table_args__ = (Index("ix_llm_calls_created_at", "created_at"),)

    id: Mapped[int] = _pk()
    lot_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("lots.id", ondelete="SET NULL"), index=True)
    stage: Mapped[str] = mapped_column(Text)  # classify | read_docs | match | score | kp | other
    task: Mapped[str | None] = mapped_column(Text)  # finer label, e.g. pick_sku, justify
    model: Mapped[str] = mapped_column(Text)  # requested model id
    resolved_model: Mapped[str | None] = mapped_column(Text)
    effort: Mapped[str | None] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    is_fallback: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    ok: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class Analysis(Base):
    __tablename__ = "analyses"
    __table_args__ = (Index("ix_analyses_lot_id_task", "lot_id", "task"),)

    id: Mapped[int] = _pk()
    lot_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("lots.id", ondelete="CASCADE"))
    task: Mapped[str] = mapped_column(Text)
    result: Mapped[dict] = mapped_column(JSONB)
    prompt_version: Mapped[str] = mapped_column(Text)
    lot_hash: Mapped[str] = mapped_column(String(64))  # lots.content_hash the analysis was made from
    llm_call_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("llm_calls.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _created()


class CatalogSku(Base):
    """One priced store offer. Identity is `offer_id` (stable store licence id, else the offer URL);
    `sku` is NOT unique: the same article can appear in several families or price bands."""

    __tablename__ = "catalog_skus"
    __table_args__ = (
        Index("ix_catalog_skus_sku", "sku"),
        Index("ix_catalog_skus_sku_norm", "sku_norm"),
        Index("ix_catalog_skus_vendor", "vendor"),
        Index("ix_catalog_skus_vendor_slug", "vendor_slug"),
        Index("ix_catalog_skus_active", "active"),
        Index("ix_catalog_skus_name_trgm", "name", postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),
        CheckConstraint("vat IS NULL OR (vat >= 0 AND vat < 1)", name="vat_fraction"),
    )

    id: Mapped[int] = _pk()
    offer_id: Mapped[str] = mapped_column(Text, unique=True)  # str(licence_id), or url when no id
    licence_id: Mapped[int | None] = mapped_column(BigInteger)
    sku: Mapped[str] = mapped_column(Text)  # store article as shown (may be synthetic STORE-ID-...)
    sku_norm: Mapped[str] = mapped_column(Text)  # upper-case, no spaces/dashes: see catalog lane
    vendor: Mapped[str | None] = mapped_column(Text)
    vendor_slug: Mapped[str | None] = mapped_column(Text)  # normalised vendor key for search filters
    family: Mapped[str | None] = mapped_column(Text)  # family_slug
    name: Mapped[str] = mapped_column(Text)  # full_name
    price: Mapped[Decimal | None] = mapped_column(Money)  # store retail price, RUB
    list_price: Mapped[Decimal | None] = mapped_column(Money)
    currency: Mapped[str | None] = mapped_column(String(3))
    vat: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))  # fraction: 0.22, 0 (exempt); None = unknown
    price_includes_vat: Mapped[bool | None] = mapped_column(Boolean)
    min_qty: Mapped[int | None] = mapped_column(Integer)
    max_qty: Mapped[int | None] = mapped_column(Integer)
    on_request: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    term_months: Mapped[int | None] = mapped_column(Integer)  # None = perpetual or unknown
    license_type: Mapped[str | None] = mapped_column(Text)  # new | renewal | upgrade | ...
    perpetual: Mapped[bool | None] = mapped_column(Boolean)  # None = not stated
    seat_min: Mapped[int | None] = mapped_column(Integer)  # seat band stated in the offer name
    seat_max: Mapped[int | None] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))  # false = gone from the last snapshot
    url: Mapped[str | None] = mapped_column(Text)
    raw: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Match(Base):
    __tablename__ = "matches"
    __table_args__ = (
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence"),
        CheckConstraint(_in("method", MATCH_METHODS), name="method"),
    )

    id: Mapped[int] = _pk()
    lot_item_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("lot_items.id", ondelete="CASCADE"), unique=True)
    offer_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("catalog_skus.offer_id", ondelete="SET NULL", onupdate="CASCADE"))  # None = no match
    sku: Mapped[str | None] = mapped_column(Text)  # snapshot of catalog_skus.sku
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    method: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    needs_check: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    shortlist: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    llm_call_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("llm_calls.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _created()


class Deal(Base):
    __tablename__ = "deals"
    __table_args__ = (
        CheckConstraint("met IS NULL OR (met >= 0 AND met <= 5)", name="met"),
        CheckConstraint(_in("kp_status", KP_STATUSES), name="kp_status"),
        CheckConstraint(_in("status", DEAL_STATUSES), name="status"),
        Index("ix_deals_met_priority", "met", "priority"),
    )

    id: Mapped[int] = _pk()
    lot_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("lots.id", ondelete="CASCADE"), unique=True)
    # {"C1": {"state": "pass"|"fail"|"unknown", "why": "...", "evidence": "..."}, ...}
    criteria: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    met: Mapped[int | None] = mapped_column(Integer)  # x of 5
    offer_ex_vat: Mapped[Decimal | None] = mapped_column(Money)  # store price total, ex VAT
    cost_ex_vat: Mapped[Decimal | None] = mapped_column(Money)  # store price minus vendor discount
    margin: Mapped[Decimal | None] = mapped_column(Money)  # оценка
    headroom: Mapped[Decimal | None] = mapped_column(Money)  # НМЦ - offer, same VAT basis; None = unknown
    priority: Mapped[Decimal | None] = mapped_column(Numeric(6, 4))
    reason: Mapped[str | None] = mapped_column(Text)
    review_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    kp_status: Mapped[str] = mapped_column(Text, server_default=text("'none'"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'new'"))
    lot_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class Quote(Base):
    """A versioned КП. A price edit creates a new revision; files render from one revision."""

    __tablename__ = "quotes"
    __table_args__ = (
        UniqueConstraint("deal_id", "revision", name="uq_quotes_deal_id_revision"),
        CheckConstraint(_in("status", QUOTE_STATUSES), name="status"),
        CheckConstraint(_in("source", QUOTE_SOURCES), name="source"),
        CheckConstraint("revision >= 1", name="revision"),
    )

    id: Mapped[int] = _pk()
    deal_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("deals.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, server_default=text("'draft'"))
    source: Mapped[str] = mapped_column(Text, server_default=text("'auto'"))
    lot_hash: Mapped[str] = mapped_column(String(64))  # lot version the quote was built from
    total_ex_vat: Mapped[Decimal | None] = mapped_column(Money)
    vat_total: Mapped[Decimal | None] = mapped_column(Money)
    total_with_vat: Mapped[Decimal | None] = mapped_column(Money)
    validity_days: Mapped[int | None] = mapped_column(Integer)
    valid_until: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class QuoteLine(Base):
    __tablename__ = "quote_lines"
    __table_args__ = (
        UniqueConstraint("quote_id", "position", name="uq_quote_lines_quote_id_position"),
        CheckConstraint(_in("vat_mode", VAT_MODES), name="vat_mode"),
        CheckConstraint("vat IS NULL OR (vat >= 0 AND vat < 1)", name="vat_fraction"),
    )

    id: Mapped[int] = _pk()
    quote_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("quotes.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    lot_item_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("lot_items.id", ondelete="SET NULL"))
    offer_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("catalog_skus.offer_id", ondelete="SET NULL", onupdate="CASCADE"))
    sku: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    qty: Mapped[Decimal] = mapped_column(Qty)
    unit: Mapped[str | None] = mapped_column(Text)
    catalog_price: Mapped[Decimal | None] = mapped_column(Money)  # snapshot at quote time
    catalog_price_at: Mapped[datetime | None] = mapped_column(TS)
    vat: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))  # fraction, snapshot
    vat_mode: Mapped[str] = mapped_column(Text, server_default=text("'unknown'"))
    discount_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    override_price: Mapped[Decimal | None] = mapped_column(Money)  # manager edit, wins over catalog
    unit_price: Mapped[Decimal] = mapped_column(Money)  # final price per unit, ex VAT
    line_ex_vat: Mapped[Decimal] = mapped_column(Money)
    line_vat: Mapped[Decimal] = mapped_column(Money)
    line_total: Mapped[Decimal] = mapped_column(Money)


class KpFile(Base):
    __tablename__ = "kp_files"
    __table_args__ = (
        UniqueConstraint("quote_id", "kind", name="uq_kp_files_quote_id_kind"),
        CheckConstraint(_in("kind", KP_KINDS), name="kind"),
    )

    id: Mapped[int] = _pk()
    quote_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("quotes.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    path: Mapped[str] = mapped_column(Text)  # relative to settings.data_dir
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created()


class Notification(Base):
    """Idempotent delivery: Telegram key = deal + event, e-mail key = recipient + MSK date."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(_in("channel", CHANNELS), name="channel"),
        CheckConstraint(_in("status", NOTIFY_STATUSES), name="status"),
    )

    id: Mapped[int] = _pk()
    channel: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True)
    deal_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("deals.id", ondelete="SET NULL"))
    recipient: Mapped[str] = mapped_column(Text)
    event: Mapped[str] = mapped_column(Text)  # qualified_5of5 | daily_digest | ...
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _created()
    sent_at: Mapped[datetime | None] = mapped_column(TS)


class Setting(Base):
    """Runtime-editable settings (threshold, discount per vendor, weights, buffers) as key -> jsonb."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[dict | list | int | float | str | bool] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = _pk()
    login: Mapped[str] = mapped_column(Text, unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()
