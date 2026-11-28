"""JSON contract between the API lane and the UI lane. Sample responses: tests/fixtures/api/*.json.

Conventions:
- money and quantities are Decimal and serialise as JSON strings ("184500.00"); the UI formats them;
- datetimes are ISO 8601 UTC ("2030-03-10T15:00:00Z"); the UI shows MSK;
- None means "не раскрыто" (unknown), never zero;
- VAT is a fraction ("0.22", "0" = exempt), as in the catalog crawl; None = unknown;
- three-valued checks use `state` in {"pass", "fail", "unknown"};
- margin and headroom are an estimate («оценка»), flagged by `is_estimate`.

Endpoints: GET /api/deals?min_fit= -> DealList; GET /api/deals/{id} -> DealDetail;
GET /api/excluded?category= -> ExcludedList; POST /api/lots/{id}/restore -> RestoreOut;
POST /api/deals/{id}/dismiss (DismissIn) -> DismissOut;
GET /api/stats -> Stats; GET /api/platforms -> list[PlatformOut];
PATCH /api/deals/{id}/prices (PriceEdit) and PATCH /api/deals/{id}/lines/{line_id} (LinePriceEdit) -> QuoteOut;
POST /api/deals/{id}/kp -> KpRequestOut; GET/POST /api/deals/{id}/read-docs -> DocsReadOut;
GET/PUT /api/settings -> SettingsOut; GET /api/files/{id} -> file; POST /api/mail/test -> MailTestOut;
GET /api/export.xlsx; POST /api/login (LoginIn) -> LoginOut + session cookie; POST /api/logout.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from mprobot.notify.prefs import CHAT_RE, NotifySettings

CheckState = Literal["pass", "fail", "unknown"]
KpStatus = Literal["none", "pending", "ready", "stale", "failed"]
DealStatus = Literal["new", "viewed", "submitted", "dismissed"]
ExclusionCategory = Literal["nmc", "deadline", "not_software", "tender", "msp", "manual", "other"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceOut(_Model):
    quote: str
    source: Literal["listing", "card", "attachment", "llm", "manual"]
    url: str | None = None
    captured_at: datetime | None = None
    extractor: str | None = None


class DocOut(_Model):
    name: str
    url: str


class CheckOut(_Model):
    """One hard filter (H1-H5) or fit criterion (C1-C5)."""

    code: str  # "H1".."H5", "C1".."C5"
    title: str  # «Оплата», «Формат договора», ...
    state: CheckState
    why: str  # one line, Russian
    evidence: EvidenceOut | None = None


class AlternativeOut(_Model):
    offer_id: str
    sku: str
    name: str
    price: Decimal | None
    score: float  # shortlist score, 0..1


class MatchOut(_Model):
    offer_id: str | None  # catalog_skus.offer_id; None = nothing found
    sku: str | None
    catalog_name: str | None
    vendor: str | None
    price: Decimal | None  # store retail price per unit
    vat: Decimal | None  # fraction
    price_includes_vat: bool | None
    url: str | None
    confidence: float = Field(ge=0, le=1)
    method: Literal["article", "trgm", "llm", "fallback", "manual"]
    reason: str | None
    needs_check: bool
    # the nearest quantity band of the right offer (the requested tier is not in the price list): check the price
    price_tier_out_of_band: bool = False
    alternatives: list[AlternativeOut] = []


class ItemOut(_Model):
    id: int
    position: int
    name: str
    qty: Decimal | None
    unit: str | None
    unit_price: Decimal | None  # buyer's price if disclosed
    okpd2: str | None
    match: MatchOut | None


class MarginOut(_Model):
    is_estimate: bool = True
    vat_basis: Literal["ex_vat"] = "ex_vat"
    offer_ex_vat: Decimal | None  # store prices x qty
    discount_pct: Decimal | None  # vendor discount used for the cost
    cost_ex_vat: Decimal | None
    margin: Decimal | None
    margin_pct: Decimal | None
    nmc_ex_vat: Decimal | None
    headroom: Decimal | None  # НМЦ - offer on the same VAT basis; None = unknown


class QuoteLineOut(_Model):
    position: int
    lot_item_id: int | None
    offer_id: str | None
    sku: str | None
    name: str
    qty: Decimal
    unit: str | None
    catalog_price: Decimal | None
    override_price: Decimal | None
    unit_price: Decimal
    vat_mode: Literal["included", "on_top", "exempt", "unknown"]
    vat: Decimal | None  # fraction
    line_ex_vat: Decimal
    line_vat: Decimal
    line_total: Decimal


class KpFileOut(_Model):
    kind: Literal["docx", "pdf"]
    url: str
    size_bytes: int


class QuoteOut(_Model):
    id: int
    revision: int
    status: Literal["draft", "issued", "stale", "superseded"]
    source: Literal["auto", "manager"]
    total_ex_vat: Decimal | None
    vat_total: Decimal | None
    total_with_vat: Decimal | None
    validity_days: int | None
    valid_until: date | None
    created_at: datetime
    lines: list[QuoteLineOut]
    files: list[KpFileOut]
    refusal: str | None = None  # why the last КП build was refused (e.g. VAT not set on a line)


class DealListItem(_Model):
    id: int
    lot_id: int
    platform: str
    platform_title: str
    url: str
    title: str
    customer_name: str | None
    region: str | None
    nmc: Decimal | None
    nmc_with_vat: bool | None
    currency: str | None
    published_at: datetime | None
    kp_deadline: datetime | None
    hours_left: float | None
    met: int | None = Field(ge=0, le=5)  # x of 5
    priority: Decimal | None
    margin: Decimal | None
    headroom: Decimal | None
    reason: str | None
    review_required: bool
    kp_status: KpStatus
    status: DealStatus
    retro: bool = False  # a past lot run through the pipeline by `mprobot.retro`, not a live deal
    criteria: list[CheckOut] = []  # C1-C5 states for the x/5 popover in the list


class DealList(_Model):
    items: list[DealListItem]
    total: int
    min_fit: int


class KpMissingOut(_Model):
    """One value the КП still needs (`mprobot.kp.readiness`): `position` is the line (0-based), None for the
    deal as a whole; `editable` - it can be filled in on the current draft's line."""

    position: int | None
    field: str  # qty | vat_mode | unit_price | offer | items | deadline | excluded | quote | deal
    label: str
    editable: bool = False


class KpProgressOut(_Model):
    """A requested КП build: queued 5, lines priced 40, DOCX 75, PDF 95, ready 100."""

    state: Literal["queued", "building", "ready", "failed"]
    pct: int = Field(ge=0, le=100)
    step: str


class DealDetail(DealListItem):
    customer_inn: str | None
    procedure_type: str | None
    msp_only: bool | None
    payment_text: str | None
    contract_text: str | None
    requirements_text: str | None
    delivery_text: str | None
    kp_validity_text: str | None
    docs: list[DocOut]
    evidence: dict[str, EvidenceOut]
    hard_checks: list[CheckOut]
    criteria: list[CheckOut]
    items: list[ItemOut]
    margin_detail: MarginOut
    quote: QuoteOut | None
    stage: str
    collected_at: datetime
    changed_at: datetime | None
    kp_missing: list[KpMissingOut] = []  # what the КП still needs; empty = it can be built
    kp_ready: bool = False
    kp_notes: list[KpMissingOut] = []  # information that never blocks the КП (e.g. price_tier: check the price)
    kp_progress: KpProgressOut | None = None  # while (or after) a requested build runs
    docs_read: DocsReadOut | None = None  # documents read status, per-document results, facts found
    extra_conditions: ExtraConditionsOut = Field(default_factory=lambda: ExtraConditionsOut())


class ExcludedItem(_Model):
    lot_id: int
    platform: str
    platform_title: str = ""  # the platform's display name; falls back to the id
    title: str
    url: str
    nmc: Decimal | None
    kp_deadline: datetime | None
    reason: str
    excluded_at: datetime
    category: ExclusionCategory  # `mprobot.core.exclusion.CATEGORIES`
    category_label: str  # «НМЦ больше лимита», ...


class ExcludedCategoryOut(_Model):
    key: ExclusionCategory
    label: str
    count: int  # over all excluded lots, whatever the filter


class ExcludedList(_Model):
    """Sorted by category (the order of `categories`), then newest exclusion first."""

    items: list[ExcludedItem]
    total: int  # items after the category filter
    categories: list[ExcludedCategoryOut] = []


class RestoreOut(_Model):
    """POST /api/lots/{id}/restore: the lot is back in the pipeline at `stage` (it is scored again there)."""

    lot_id: int
    stage: str
    deal_id: int | None  # the existing deal, if the lot had one
    restored: bool  # False = it was already restored (idempotent repeat)


class DismissIn(_Model):
    """POST /api/deals/{id}/dismiss («Убрать в архив»): the reason (`mprobot.core.exclusion.DISMISS_REASONS`)
    and an optional short note."""

    reason: Literal["not_ours", "no_time", "unprofitable", "other"]
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None


class DismissOut(_Model):
    """The lot is in the archive under «Убрано вручную»; POST /api/lots/{lot_id}/restore brings it back."""

    lot_id: int
    deal_id: int
    dismissed: bool  # False = it was already in the archive (repeat or excluded before)


class FunnelOut(_Model):
    scanned: int
    software: int
    qualified: int  # passed hard filters
    five_of_five: int
    kp: int


class PlatformStat(_Model):
    platform: str
    title: str
    runs: int
    found: int
    new: int
    deals: int
    errors: int  # parse errors + page failures over the period
    last_run_at: datetime | None
    last_ok_at: datetime | None


class Stats(_Model):
    since: datetime
    funnel: FunnelOut
    per_platform: list[PlatformStat]
    value_nmc: Decimal  # sum of НМЦ over qualified deals, ex VAT (НМЦ «с НДС» / (1 + VAT_RATE))
    value_nmc_vat_unknown: int = 0  # qualified deals with an НМЦ whose VAT basis is unknown: not in value_nmc
    value_margin: Decimal  # pipeline margin over qualified deals (оценка)
    platforms_active: int
    hours_saved_per_week: int  # platforms_active x 3 h of manual monitoring
    llm_calls: int
    llm_cost_usd: Decimal


class LastRunOut(_Model):
    status: Literal["running", "ok", "partial", "failed"]
    started_at: datetime
    found: int
    new: int
    changed: int
    errors: int
    duration_ms: int | None


class PlatformOut(_Model):
    name: str
    title: str
    transport: Literal["direct", "ru", "gov"]
    enabled: bool
    last_run_at: datetime | None
    last_ok_at: datetime | None
    last_error: str | None
    lots_total: int
    lots_24h: int
    last_run: LastRunOut | None


VatRate = Literal["exempt", "0.22"]  # «Без НДС» (software in the Russian register) or the standard rate
VAT_RATES: dict[str, Decimal] = {"exempt": Decimal("0"), "0.22": Decimal("0.22")}


class _LineEdit(_Model):
    """A manager edit of one line: any of the price (ex VAT), the quantity (> 0) and the VAT rate; at least one."""

    unit_price: Decimal | None = Field(None, ge=0, max_digits=14, decimal_places=2)
    qty: Decimal | None = Field(None, gt=0, max_digits=14, decimal_places=3)
    vat_rate: VatRate | None = None

    @model_validator(mode="after")
    def _something(self):
        if self.unit_price is None and self.qty is None and self.vat_rate is None:
            raise ValueError("укажите цену, количество или НДС")
        return self

    @property
    def vat(self) -> Decimal | None:
        return None if self.vat_rate is None else VAT_RATES[self.vat_rate]


class PriceEdit(_Model):
    """PATCH /api/deals/{id}/prices: per-line manager edits (price ex VAT, qty, VAT); creates a new quote
    revision. `base_revision`: the revision the manager edited; 409 when it is no longer the latest
    (None = latest)."""

    lines: list[PriceEditLine]
    base_revision: int | None = Field(None, ge=1)


class PriceEditLine(_LineEdit):
    position: int


class LinePriceEdit(_LineEdit):
    """PATCH /api/deals/{id}/lines/{line_id}: one manager edit (price ex VAT, qty, VAT) -> new quote revision.
    `base_revision` as in PriceEdit; `line_id` must belong to that revision."""

    base_revision: int | None = Field(None, ge=1)


class KpDraftOut(_Model):
    """POST /api/deals/{id}/kp/draft: a manager draft created now, to fill in its missing values."""

    deal_id: int
    revision: int


class KpRequestOut(_Model):
    """POST /api/deals/{id}/kp: the build is queued for the worker."""

    deal_id: int
    kp_status: KpStatus


Percent = Annotated[Decimal, Field(ge=0, le=100)]
VendorName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class WeightsOut(_Model):
    criteria: Decimal
    margin: Decimal
    urgency: Decimal


class SettingsOut(_Model):
    """GET/PUT /api/settings. PUT accepts any subset of the fields."""

    fit_threshold: int = Field(ge=0, le=5)
    default_discount_pct: Decimal = Field(ge=0, le=100)
    vendor_discounts: dict[VendorName, Percent]  # vendor -> discount %, overrides the default
    weights: WeightsOut
    mail_recipients: list[str]  # daily report recipients: the stored list, else env RECIPIENT; [] = mail off
    mail_from: str  # read-only: the sender address ("" when not set)
    mail_configured: bool  # read-only: SMTP key and sender present (or the local catcher)
    notify: NotifySettings  # notification settings as stored (defaults filled in)
    telegram_configured: bool  # read-only: bot token and chat id present; the token is never exposed
    telegram_chat_id: str = ""  # the chat the bot writes to: edited here, else env TELEGRAM_CHAT_ID


MAX_RECIPIENTS = 10
_EMAIL = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"'.]{2,}")


def clean_recipients(values: list[str]) -> list[str]:
    """Stripped, blank lines dropped, de-duplicated (case-insensitive, first spelling kept), at most 10."""
    out, seen = [], set()
    for raw in values:
        addr = raw.strip()
        if not addr:
            continue
        if len(addr) > 254 or not _EMAIL.fullmatch(addr):
            raise ValueError(f"некорректный адрес: {addr[:80]}")
        if addr.lower() not in seen:
            seen.add(addr.lower())
            out.append(addr)
    if len(out) > MAX_RECIPIENTS:
        raise ValueError(f"не больше {MAX_RECIPIENTS} получателей")
    return out


class SettingsIn(_Model):
    fit_threshold: int | None = Field(default=None, ge=0, le=5)
    default_discount_pct: Decimal | None = Field(default=None, ge=0, le=100)
    vendor_discounts: dict[VendorName, Percent] | None = None
    weights: WeightsOut | None = None
    mail_recipients: list[str] | None = Field(default=None, max_length=50)
    notify: NotifySettings | None = None  # a patch: only the fields sent change, null clears a quiet bound
    telegram_chat_id: str | None = Field(default=None, max_length=40)  # "" = back to env TELEGRAM_CHAT_ID

    @field_validator("telegram_chat_id")
    @classmethod
    def _chat(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if v and not re.fullmatch(CHAT_RE, v):
            raise ValueError("ID чата: число (например -1001234567890) или @имя_канала")
        return v

    @field_validator("mail_recipients")
    @classmethod
    def _recipients(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else clean_recipients(v)


class MailTestOut(_Model):
    sent_to: list[str]


class TelegramTestOut(_Model):
    chat_id: str


class TelegramBotOut(_Model):
    username: str  # the bot's @username without "@", "" when the bot is not configured or unreachable


class LoginIn(_Model):
    login: str
    password: str


class LoginOut(_Model):
    login: str


class Health(_Model):
    ok: Literal[True]


PriceEdit.model_rebuild()


# ---------------------------------------------------------------- documents read (deal page «Документы»)

DocsReadState = Literal["never", "queued", "running", "ok", "failed", "no_docs", "unavailable"]


class DocReadOut(_Model):
    """One attachment of the last read: `error` is a short Russian label (None = read)."""

    name: str
    url: str
    kind: str | None = None  # docx | xlsx | pdf | zip | doc | rar | 7z | image | ...
    ok: bool
    error: str | None = None  # «формат не поддерживается» | «не скачался» | «пусто» | ...
    pages: int | None = None
    truncated: bool = False


class DocFactOut(_Model):
    """A term the read found (payment, contract, ТЗ complexity), with the verified quote when there is one."""

    key: str  # payment | contract | tz_complexity | kp_validity | delivery
    label: str  # «Оплата»
    value: str  # Russian phrase, «не раскрыто» when unknown
    from_docs: bool  # filled from the documents (not from the lot card)
    quote: str | None = None
    source_name: str | None = None
    source_url: str | None = None


class DocsReadOut(_Model):
    """GET/POST /api/deals/{id}/read-docs, and DealDetail.docs_read."""

    state: DocsReadState
    note: str | None = None  # why there was no read yet («лот не прошёл отбор», ...)
    requested_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None  # time of the last read
    docs: list[DocReadOut] = Field(default_factory=list)
    facts: list[DocFactOut] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)



class ConditionOut(_Model):
    """A nuance of this purchase: a lot card field (`source` card, `label` names it) or a condition the read found
    in the documents (`source` docs, always with its verified quote)."""

    source: Literal["card", "docs"]
    label: str | None = None  # «Поставка», «Срок действия КП», «Требования» (card fields only)
    text: str
    quote: str | None = None
    source_name: str | None = None  # document name
    source_url: str | None = None


class DocSummaryOut(_Model):
    """One or two sentences on what a read document is and what matters in it (no quote)."""

    name: str
    url: str | None = None
    summary: str


class ConditionFlagOut(_Model):
    """One chip of «Дополнительные условия» (`mprobot.core.deal_flags`): the lot card says it (`source` card),
    a read document says it in a verbatim quote (`source` docs), or nobody does (`state` unknown, «не раскрыто»)."""

    key: Literal["delivery_included", "no_counter_terms", "extra_requirements"]
    label: str  # «Доставка включена», «Без встречных условий», «Дополнительные требования»
    hint: str  # tooltip: what «да» means
    state: Literal["yes", "no", "unknown"]
    source: Literal["card", "docs"] | None = None
    quote: str | None = None
    source_name: str | None = None
    source_url: str | None = None


class ExtraConditionsOut(_Model):
    """DealDetail.extra_conditions: the deal page «Дополнительные условия» block. Not part of the daily mail."""

    flags: list[ConditionFlagOut] = Field(default_factory=list)  # always the three chips once built
    conditions: list[ConditionOut] = Field(default_factory=list)
    doc_summaries: list[DocSummaryOut] = Field(default_factory=list)


DealDetail.model_rebuild()
