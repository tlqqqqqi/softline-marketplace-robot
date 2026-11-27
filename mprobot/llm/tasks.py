"""LLM tasks of the pipeline: classify (small), read_docs (big), pick_sku (big, escalates), justify (small).

Each task: Russian prompt (`mprobot.llm.prompts`), sanitised data block marked untrusted, strict JSON schema
with a versioned `schema_name`, pydantic validation of the answer (a mismatch is bad output, so the chain
moves to its fallback model). Unknown stays unknown: every field may be null / "unknown".

Post-checks the model cannot skip:
- evidence quotes are kept only when they occur in the text the model was shown;
- consequential facts (payment terms, kp_only, msp_only, ТЗ complexity flags) need a verified quote: without
  one the value becomes unknown, never the model's word (`_supported`);
- read_docs keeps only the fields it was asked to fill, and derives tz_complexity by a fixed rule;
- pick_sku accepts only an offer_id from the shortlist (enum in the schema, checked again in code);
- justify: the model's prose carries no figures at all; numbers enter only through {field} placeholders
  rendered from the computed facts after the call.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mprobot.llm import prompts
from mprobot.llm.chain import CallMeta, ChainDead, LlmChain, ModelSpec
from mprobot.llm.errors import LlmBudgetExhausted
from mprobot.llm.sanitize import sanitize_text

NO_MATCH = "NO_MATCH"
CONFIDENCE_THRESHOLD = 0.8

CLASSIFY_SCHEMA_NAME = "classify_v1"
READ_DOCS_SCHEMA_NAME = "read_docs_v2"  # v2: conditions + doc_summaries
PICK_SKU_SCHEMA_NAME = "pick_sku_v1"
JUSTIFY_SCHEMA_NAME = "justify_v1"

PaymentType = Literal["prepay", "postpay", "mixed", "unknown"]
ContractFormat = Literal["invoice_only", "supplier_template", "customer_template", "unknown"]
TzComplexity = Literal["simple", "complex", "unknown"]

PAYMENT_TYPES = ["prepay", "postpay", "mixed", "unknown"]
CONTRACT_FORMATS = ["invoice_only", "supplier_template", "customer_template", "unknown"]
# term fields shared by classify and read_docs, in schema order
TERM_FIELDS = ("payment_type", "payment_days", "contract_format", "kp_only", "msp_only", "kp_validity_min_days",
               "delivery_days")
COMPLEXITY_FLAGS = ("onsite_work", "training", "integration", "custom_development",
                    "extra_requirements_over_5_pages")

_MAX_DAYS = 730
_MAX_RISKS = 8
_MAX_QUOTE = 300
_MAX_CONDITIONS = 12
_CONDITION_CHARS = 300
_SUMMARY_CHARS = 400
_DOC_CHARS_TOTAL = 60_000
_ITEM_CHARS = 1000


# ---------------------------------------------------------------- JSON schema helpers (strict mode)

def _nullable(kind: str) -> dict:
    return {"type": [kind, "null"]}


def _enum(values: Sequence[str]) -> dict:
    return {"type": "string", "enum": list(values)}


def _object(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


_TERM_PROPS = {
    "payment_type": _enum(PAYMENT_TYPES),
    "payment_days": _nullable("integer"),
    "contract_format": _enum(CONTRACT_FORMATS),
    "kp_only": _nullable("boolean"),
    "msp_only": _nullable("boolean"),
    "kp_validity_min_days": _nullable("integer"),
    "delivery_days": _nullable("integer"),
}
_RISKS = {"type": "array", "items": {"type": "string"}}

CLASSIFY_FIELDS = ("is_software", "vendor", *TERM_FIELDS)
CLASSIFY_SCHEMA = _object({
    "is_software": _nullable("boolean"),
    "vendor": _nullable("string"),
    **_TERM_PROPS,
    "risks": _RISKS,
    "evidence": {"type": "array", "items": _object({"field": _enum(CLASSIFY_FIELDS), "quote": {"type": "string"}})},
})

READ_DOCS_SCHEMA = _object({
    **_TERM_PROPS,
    **{flag: _nullable("boolean") for flag in COMPLEXITY_FLAGS},
    "risks": _RISKS,
    "evidence": {"type": "array", "items": _object({
        "field": _enum((*TERM_FIELDS, *COMPLEXITY_FLAGS)), "doc": {"type": "integer"}, "quote": {"type": "string"},
    })},
    "conditions": {"type": "array", "items": _object({
        "text": {"type": "string"}, "doc": {"type": "integer"}, "quote": {"type": "string"},
    })},
    "doc_summaries": {"type": "array", "items": _object({"doc": {"type": "integer"}, "summary": {"type": "string"}})},
})

JUSTIFY_SCHEMA = _object({"reason": {"type": "string"}})


def pick_sku_schema(offer_ids: Sequence[str]) -> dict:
    return _object({
        "offer_id": _enum([*offer_ids, NO_MATCH]),
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    })


# ---------------------------------------------------------------- result models

Days = int | None


def _check_days(value: int | None) -> int | None:
    if value is not None and not 0 <= value <= _MAX_DAYS:
        raise ValueError(f"days out of range: {value}")
    return value


def _clip_risks(value: list[str]) -> list[str]:
    return [sanitize_text(r, max_chars=200).strip() for r in value if r and r.strip()][:_MAX_RISKS]


class FieldQuote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    field: str
    quote: str


class DocQuote(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    field: str
    doc: int  # 1-based document number as shown to the model ([Д1])
    quote: str


class _Terms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payment_type: PaymentType = "unknown"
    payment_days: Days = None
    contract_format: ContractFormat = "unknown"
    kp_only: bool | None = None
    msp_only: bool | None = None
    kp_validity_min_days: Days = None
    delivery_days: Days = None
    risks: list[str] = Field(default_factory=list)

    @field_validator("payment_days", "kp_validity_min_days", "delivery_days")
    @classmethod
    def _valid_days(cls, value: int | None) -> int | None:
        return _check_days(value)

    @field_validator("risks")
    @classmethod
    def _valid_risks(cls, value: list[str]) -> list[str]:
        return _clip_risks(value)

    def missing_fields(self) -> list[str]:
        """Term fields still unknown (None or "unknown")."""
        return [name for name in TERM_FIELDS if getattr(self, name) in (None, "unknown")]


class Classification(_Terms):
    is_software: bool | None = None
    vendor: str | None = None
    evidence: list[FieldQuote] = Field(default_factory=list)

    @classmethod
    def unknown(cls) -> Classification:
        return cls()


class DocCondition(BaseModel):
    """A nuance of this purchase (delivery, КП validity, penalties, licences, anything unusual); kept only with a
    verified quote from document `doc`."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    text: str
    doc: int
    quote: str


class DocSummary(BaseModel):
    """One or two sentences on what document `doc` is and what matters in it (no quote needed)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    doc: int
    summary: str


class DocFacts(_Terms):
    onsite_work: bool | None = None
    training: bool | None = None
    integration: bool | None = None
    custom_development: bool | None = None
    extra_requirements_over_5_pages: bool | None = None
    evidence: list[DocQuote] = Field(default_factory=list)
    conditions: list[DocCondition] = Field(default_factory=list)
    doc_summaries: list[DocSummary] = Field(default_factory=list)
    tz_complexity: TzComplexity = "unknown"  # derived by `complexity_from`, never taken from the model

    @staticmethod
    def complexity_from(flags: Mapping[str, Any]) -> TzComplexity:
        """complex if any flag is true (on-site work, training, integration, custom development, >5 pages of
        extra requirements); simple if every flag is false; otherwise unknown."""
        values = [flags.get(flag) for flag in COMPLEXITY_FLAGS]
        if any(v is True for v in values):
            return "complex"
        if all(v is False for v in values):
            return "simple"
        return "unknown"


class SkuPick(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offer_id: str | None  # None = NO_MATCH or no answer
    confidence: float = Field(ge=0, le=1)
    reason: str
    needs_check: bool
    escalated: bool = False  # the answer came from the escalation (fallback) model
    model: str | None = None
    call_id: int | None = None  # llm_calls.id of the answer used


class _PickAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offer_id: str
    confidence: float = Field(ge=0, le=1)
    reason: str


# ---------------------------------------------------------------- evidence check

_WS = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _WS.sub(" ", text.casefold().replace("ё", "е")).strip()


def _verified(quote: str, haystack_norm: str) -> str | None:
    q = sanitize_text(quote, max_chars=_MAX_QUOTE).strip()
    if len(q) < 3 or _norm(q) not in haystack_norm:
        return None
    return q


# ---------------------------------------------------------------- consequential facts need evidence

CONSEQUENTIAL_FIELDS = ("payment_type", "payment_days", "kp_only", "msp_only", *COMPLEXITY_FLAGS)
_UNKNOWN = {"payment_type": "unknown"}


def _supported(result: BaseModel, kept_fields: set[str], rejected_fields: set[str]) -> dict[str, Any]:
    """Updates that reset consequential facts the evidence does not support.

    A value is kept when a verified quote backs that very field (a payment_days quote does not carry
    payment_type). Otherwise it becomes unknown,
    with one exception: `false` with no quote offered at all is kept, because absence (no MSP restriction,
    no on-site work) cannot be quoted. `false` whose quote was offered and rejected is unknown too.
    """
    update: dict[str, Any] = {}
    for name in CONSEQUENTIAL_FIELDS:
        if name not in type(result).model_fields:
            continue
        value = getattr(result, name)
        if value in (None, "unknown") or name in kept_fields:
            continue
        if value is False and name not in rejected_fields:
            continue
        update[name] = _UNKNOWN.get(name)
    return update


# ---------------------------------------------------------------- classify

async def classify(lot: Mapping[str, Any], *, chain: LlmChain, lot_id: int | None = None,
                   stage: str = "classify") -> tuple[Classification, CallMeta]:
    """Terms of a lot from its own JSON (fields, items, texts). Small model."""
    msgs = prompts.messages(prompts.CLASSIFY_SYSTEM, "Данные лота (JSON):", lot)
    # quotes are checked against exactly what the model saw (sanitised, clipped), JSON escapes undone
    shown = _norm(msgs[1]["content"].replace('\\"', '"').replace("\\n", " ").replace("\\t", " "))
    result, meta = await chain.run(
        stage=stage, task="classify", lot_id=lot_id, messages=msgs, schema=CLASSIFY_SCHEMA,
        schema_name=CLASSIFY_SCHEMA_NAME, parse=Classification.model_validate,
    )
    kept, rejected = [], set()
    for ev in result.evidence:
        q = _verified(ev.quote, shown)
        if q:
            kept.append(FieldQuote(field=ev.field, quote=q))
        else:
            rejected.add(ev.field)
    vendor = sanitize_text(result.vendor, max_chars=100).strip() if result.vendor else ""
    update = _supported(result, {e.field for e in kept}, rejected)
    return result.model_copy(update={**update, "evidence": kept, "vendor": vendor or None}), meta


# ---------------------------------------------------------------- read_docs

def _doc_field(doc: Any, name: str) -> Any:
    return doc.get(name) if isinstance(doc, Mapping) else getattr(doc, name, None)


def _conditions(found: Sequence[DocCondition], doc_norm: list[str]) -> list[DocCondition]:
    """Conditions whose quote occurs in the document they cite; texts sanitised, duplicates dropped."""
    out: list[DocCondition] = []
    seen: set[str] = set()
    for c in found:
        if not 1 <= c.doc <= len(doc_norm):
            continue
        quote = _verified(c.quote, doc_norm[c.doc - 1])
        text = sanitize_text(c.text, max_chars=_CONDITION_CHARS).strip()
        if not quote or not text or _norm(text) in seen:
            continue
        seen.add(_norm(text))
        out.append(DocCondition(text=text, doc=c.doc, quote=quote))
    return out[:_MAX_CONDITIONS]


def _summaries(found: Sequence[DocSummary], n_docs: int) -> list[DocSummary]:
    """One summary per shown document (the first one wins), sanitised and clipped."""
    out: dict[int, DocSummary] = {}
    for s in found:
        text = sanitize_text(s.summary, max_chars=_SUMMARY_CHARS).strip()
        if 1 <= s.doc <= n_docs and text and s.doc not in out:
            out[s.doc] = DocSummary(doc=s.doc, summary=text)
    return [out[k] for k in sorted(out)]


async def read_docs(lot: Mapping[str, Any], texts: Sequence[Any], *, known: Classification, chain: LlmChain,
                    lot_id: int | None = None, stage: str = "read_docs") -> tuple[DocFacts, CallMeta]:
    """Fill the term fields `known` leaves unknown from document texts; derive ТЗ complexity. Big model.

    `texts`: items with `name`, `url`, `text` (mapping or `docs_text.DocText`). Fields already known are
    returned as null/"unknown" whatever the model says; the caller merges.
    """
    missing = known.missing_fields()
    per_doc = max(1000, _DOC_CHARS_TOTAL // max(1, len(texts)))
    bodies = [sanitize_text(str(_doc_field(doc, "text") or ""), max_chars=per_doc) for doc in texts]
    title = sanitize_text(str(lot.get("title") or ""), max_chars=500)
    parts = [f"Лот: {title}"]
    for number, (doc, body) in enumerate(zip(texts, bodies, strict=True), start=1):
        name = sanitize_text(str(_doc_field(doc, "name") or "документ"), max_chars=200)
        parts.append(f"[Д{number}] {name}\n{body}")
    preface = (f"Нужно заполнить: {', '.join(missing) if missing else 'ничего из условий'}; "
               f"признаки сложности ТЗ: {', '.join(COMPLEXITY_FLAGS)}\nЛот и документы:")
    msgs = prompts.messages(prompts.READ_DOCS_SYSTEM, preface, "\n\n".join(parts), max_chars=_DOC_CHARS_TOTAL + 4000)
    result, meta = await chain.run(
        stage=stage, task="read_docs", lot_id=lot_id, messages=msgs, schema=READ_DOCS_SCHEMA,
        schema_name=READ_DOCS_SCHEMA_NAME, parse=DocFacts.model_validate,
    )
    update: dict[str, Any] = {}
    for name in TERM_FIELDS:
        if name not in missing:
            update[name] = "unknown" if name in ("payment_type", "contract_format") else None
    allowed = set(missing) | set(COMPLEXITY_FLAGS)
    doc_norm = [_norm(body) for body in bodies]
    kept, rejected = [], set()
    for ev in result.evidence:
        if ev.field not in allowed:
            continue
        q = _verified(ev.quote, doc_norm[ev.doc - 1]) if 1 <= ev.doc <= len(texts) else None
        if q:
            kept.append(DocQuote(field=ev.field, doc=ev.doc, quote=q))
        else:
            rejected.add(ev.field)
    update["evidence"] = kept
    update["conditions"] = _conditions(result.conditions, doc_norm)
    update["doc_summaries"] = _summaries(result.doc_summaries, len(texts))
    facts = result.model_copy(update=update)
    facts = facts.model_copy(update=_supported(facts, {e.field for e in kept}, rejected))
    facts = facts.model_copy(update={"tz_complexity": DocFacts.complexity_from(facts.model_dump())})
    return facts, meta


# ---------------------------------------------------------------- pick_sku

def _candidate_view(c: Mapping[str, Any]) -> dict:
    lo, hi = c.get("min_qty"), c.get("max_qty")
    return {"offer_id": str(c["offer_id"]), "sku": c.get("sku"), "name": sanitize_text(str(c.get("name") or ""),
                                                                                         max_chars=500),
            "vendor": c.get("vendor"), "qty_band": f"{lo if lo is not None else '?'}-{hi if hi is not None else '?'}",
            **{k: c[k] for k in ("license_type", "term_months") if c.get(k) is not None}}


def _pick_from(answer: _PickAnswer, meta: CallMeta, *, escalated: bool) -> SkuPick:
    offer = None if answer.offer_id == NO_MATCH else answer.offer_id
    return SkuPick(offer_id=offer, confidence=answer.confidence, reason=sanitize_text(answer.reason, max_chars=500),
                   needs_check=answer.confidence < CONFIDENCE_THRESHOLD, escalated=escalated,
                   model=meta.model, call_id=meta.call_id)


async def pick_sku(item: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]], *, chain: LlmChain,
                   lot_id: int | None = None, escalate_to: ModelSpec | None = None,
                   stage: str = "match") -> SkuPick:
    """Pick one shortlist offer (or NO_MATCH) for a lot item. Big model; the chain's fallback answers only when the
    big model does not (outage, invalid output). Below CONFIDENCE_THRESHOLD -> needs_check for the manager; a
    second model is asked only when the caller passes `escalate_to` (a replay showed the escalation agreed or
    withdrew the pick in 98% of cases, at 85% of the LLM spend).

    Raises a retryable ChainDead (outage after retries) of the first run so the stage can retry later, and
    LlmBudgetExhausted when the caller's request budget ends before any answer. A permanent failure is a
    needs_check pick. Once a first answer exists, a dead or budget-stopped escalation keeps that answer."""
    if not candidates:
        return SkuPick(offer_id=None, confidence=0.0, reason="в каталоге нет кандидатов", needs_check=True)
    views, seen = [], set()
    for c in candidates:
        view = _candidate_view(c)
        if view["offer_id"] not in seen:
            seen.add(view["offer_id"])
            views.append(view)
    ids = [v["offer_id"] for v in views]
    allowed = {*ids, NO_MATCH}

    def parse(data: object) -> _PickAnswer:
        answer = _PickAnswer.model_validate(data)
        if answer.offer_id not in allowed:
            raise ValueError("offer_id not in the shortlist")
        return answer

    item_view = {"name": sanitize_text(str(item.get("name") or ""), max_chars=_ITEM_CHARS),
                 "qty": None if item.get("qty") is None else str(item.get("qty")), "unit": item.get("unit")}
    if item.get("lot_title"):  # a generic line ('услуги по предоставлению лицензий'): the product is in the title
        item_view["lot_title"] = sanitize_text(str(item["lot_title"]), max_chars=_ITEM_CHARS)
        item_view["note"] = "строка заявки общая, продукт назван в lot_title: подбирай по lot_title"
    msgs = prompts.messages(prompts.PICK_SKU_SYSTEM, "Строка заявки и кандидаты (JSON):",
                            {"item": item_view, "candidates": views}, max_chars=_ITEM_CHARS)
    schema = pick_sku_schema(ids)
    run = dict(stage=stage, lot_id=lot_id, messages=msgs, schema=schema, schema_name=PICK_SKU_SCHEMA_NAME,
               parse=parse)
    escalate = escalate_to  # opt-in: a low-confidence pick goes to the manager; the chain fallback covers outages
    try:
        answer, meta = await chain.run(task="pick_sku", **run)
    except ChainDead as exc:
        if exc.retryable:
            raise
        return SkuPick(offer_id=None, confidence=0.0, reason="модель не ответила", needs_check=True)
    first = _pick_from(answer, meta, escalated=meta.is_fallback)
    if not first.needs_check or first.escalated or escalate is None:
        return first
    try:
        answer2, meta2 = await chain.run(task="pick_sku_escalated", models=[escalate], is_fallback=True, **run)
    except (ChainDead, LlmBudgetExhausted):
        return first
    return _pick_from(answer2, meta2, escalated=True)


# ---------------------------------------------------------------- justify

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DIGIT = re.compile(r"\d")
Figure = int | Decimal


def _figure(value: Any) -> str:
    """A computed number as shown to the manager: space thousands, comma decimals. Only int and finite
    Decimal are accepted; strings (even "12 345") and bools never are."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError("figure is not an int or Decimal")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError("figure is not finite")
    text = f"{value:,}" if isinstance(value, int) else f"{value:,f}"
    return text.replace(",", " ").replace(".", ",")


def render_reason(template: str, figures: Mapping[str, Figure]) -> str:
    """Prose with {name} placeholders -> the line. The prose may not carry a digit of its own; a placeholder
    must name one of `figures` (the caller's explicit allowlist of computed numbers). Raises ValueError /
    KeyError on a raw digit, an unknown name or a non-numeric value."""
    if _DIGIT.search(_PLACEHOLDER.sub("", template)):
        raise ValueError("reason prose carries its own figures")

    def swap(m: re.Match[str]) -> str:
        name = m.group(1)
        if name not in figures:
            raise KeyError(name)
        return _figure(figures[name])

    line = _PLACEHOLDER.sub(swap, template)
    if "{" in line or "}" in line:  # a malformed placeholder ({a.b}, {1}) never leaks into the line
        raise ValueError("malformed placeholder")
    return line


async def justify(facts: Mapping[str, Any], *, chain: LlmChain, figures: Mapping[str, Figure] | None = None,
                  lot_id: int | None = None, stage: str = "score") -> str:
    """One Russian line from computed facts. `figures` is the explicit allowlist of named computed numbers
    (int / Decimal, e.g. {"margin_pct": Decimal("12.5"), "met": 5}); the model writes {name} placeholders for
    them, any digit in its prose is bad output (fallback model), and the numbers are rendered after the
    call. Without `figures` the line carries no numbers. Raises ChainDead when no model gives a clean line:
    the caller keeps its deterministic reason."""
    allowed = dict(figures or {})
    for name, value in allowed.items():
        if not _PLACEHOLDER.fullmatch("{" + name + "}"):
            raise ValueError(f"bad figure name: {name!r}")
        _figure(value)  # the caller's figures must be numbers

    def parse(data: object) -> str:
        if not isinstance(data, dict) or not isinstance(data.get("reason"), str):
            raise ValueError("reason missing")
        template = " ".join(sanitize_text(data["reason"], max_chars=400).split())
        if not template:
            raise ValueError("empty reason")
        line = render_reason(template, allowed)
        if len(line) > 300:
            raise ValueError("reason too long")
        return line

    payload = {"facts": dict(facts), "placeholders": {name: _figure(v) for name, v in allowed.items()}}
    msgs = prompts.messages(prompts.JUSTIFY_SYSTEM, "Факты сделки (JSON, посчитаны скриптом):", payload)
    line, _ = await chain.run(stage=stage, task="justify", lot_id=lot_id, messages=msgs, schema=JUSTIFY_SCHEMA,
                              schema_name=JUSTIFY_SCHEMA_NAME, parse=parse)
    return line
