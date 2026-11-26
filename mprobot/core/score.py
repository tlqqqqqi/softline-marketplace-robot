"""Hard filters H1-H5, fit criteria C1-C5, priority, ordering and the reason line. Script only.

Every check is three-valued: pass / fail / unknown. Unknown is never guessed into pass or fail.

Hard filters (any fail -> excluded; any unknown -> manager review, no automatic КП):
- H1 software: the LLM verdict (`is_software`) when known; else software words in the title or
  item names, or a software ОКПД2 -> pass; ОКПД2 given on every item, none software and no words
  -> fail; otherwise unknown.
- H2 НМЦ <= cap (settings, inclusive), RUB or currency not stated; other currency -> unknown.
- H3 КП only: the LLM `kp_only` when known; else a КП/котировки procedure name -> pass; else unknown.
- H4 not МСП-only: the lot field, else the LLM `msp_only`; else unknown.
- H5 deadline strictly later than now + buffer (settings, 24 h).

Criteria (met = count of pass):
- C1 payment: prepay pass; postpay or mixed with days <= 7 pass, > 7 fail, days unknown -> unknown.
- C2 contract: invoice_only / supplier_template pass, customer_template fail, else unknown.
- C3 ТЗ complexity: simple pass, complex fail; none / unknown -> unknown (no ТЗ is not a plus).
- C4 time: >= 48 h to the deadline and delivery term (if stated) >= 2 days -> pass; shorter -> fail;
  deadline unknown -> unknown.
- C5 catalogue fit: every item matched with confidence >= 0.8 and not flagged for check, priced
  (not on request), qty known, and the offer total within НМЦ on the same VAT basis. A conclusive
  «not in catalogue» or an offer above НМЦ -> fail. On-request prices -> unknown + flag «ручная цена».
  НМЦ VAT basis unknown: offer with VAT <= НМЦ -> pass, offer ex VAT > НМЦ -> fail, else unknown.

Priority (0..1, 4 dp) = w_c * met/5 + w_m * margin_score + w_u * urgency, weights 0.5/0.35/0.15:
- margin_score = clamp(margin ex VAT / target_margin, 0, 1), target 30 000 ₽; unknown margin = 0;
- urgency by hours to the deadline: <= 48 h -> 1, <= 96 h -> 0.6, later -> 0.3, unknown -> 0
  (the reference prioritiser's day steps 1 / 3 days, measured in hours).
Ordering: priority desc, then nearest deadline, then higher margin (unknowns last at each step).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from mprobot.core.margin import MarginResult, Offer, PricedLine, compute_margin, price_line
from mprobot.core.queries import okpd2_is_software, text_mentions_software
from mprobot.core.rule_config import RuleConfig

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
HARD_CODES = ("H1", "H2", "H3", "H4", "H5")
CRITERIA_CODES = ("C1", "C2", "C3", "C4", "C5")
FLAG_MANUAL_PRICE = "ручная цена"
FLAG_SKU_CHECK = "проверка SKU"

_KP_PROCEDURE = re.compile(r"коммерческ|(?<![\w])КП(?![\w])|котиров|запрос\w*\s+цен|ценов\w*\s+предложени", re.I)
_RUB = {None, "RUB", "RUR"}


# ---------------------------------------------------------------- formatting

def fmt_rub(value: Decimal) -> str:
    q = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, _, cents = f"{q:f}".partition(".")
    sign = "-" if whole.startswith("-") else ""
    digits = whole.lstrip("-")
    grouped = f"{int(digits):,}".replace(",", " ")
    return f"{sign}{grouped}{'' if cents == '00' else ',' + cents} ₽"


def plural_days(n: int) -> str:
    n100, n10 = abs(n) % 100, abs(n) % 10
    if n10 == 1 and n100 != 11:
        word = "день"
    elif 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        word = "дня"
    else:
        word = "дней"
    return f"{n} {word}"


def _hours_text(hours: Decimal) -> str:
    return f"{int(hours.to_integral_value(rounding=ROUND_HALF_UP))} ч"


# ---------------------------------------------------------------- inputs

@dataclass(frozen=True)
class ItemView:
    name: str
    qty: Decimal | None = None
    okpd2: str | None = None


@dataclass(frozen=True)
class LotView:
    """The lot fields the rules read; built from a `LotCandidate` or a `lots` row + its items."""

    title: str
    nmc: Decimal | None = None
    nmc_with_vat: bool | None = None
    currency: str | None = None
    kp_deadline: datetime | None = None
    procedure_type: str | None = None
    msp_only: bool | None = None
    items: tuple[ItemView, ...] = ()
    evidence: Mapping[str, Any] = field(default_factory=dict)  # field -> evidence json

    @classmethod
    def build(cls, *, items: Iterable[tuple] = (), **kw: Any) -> LotView:
        return cls(items=tuple(ItemView(*i) for i in items), **kw)

    @classmethod
    def from_candidate(cls, lot: Any) -> LotView:
        return cls(
            title=lot.title, nmc=lot.nmc, nmc_with_vat=lot.nmc_with_vat, currency=lot.currency,
            kp_deadline=lot.kp_deadline, procedure_type=lot.procedure_type, msp_only=lot.msp_only,
            items=tuple(ItemView(i.name, i.qty, i.okpd2) for i in lot.items),
            evidence={k: (v.to_json() if hasattr(v, "to_json") else v) for k, v in lot.evidence.items()},
        )

    @classmethod
    def from_row(cls, lot: Any, items: Sequence[Any]) -> LotView:
        ordered = sorted(items, key=lambda i: i.position)
        return cls(
            title=lot.title, nmc=lot.nmc, nmc_with_vat=lot.nmc_with_vat, currency=lot.currency,
            kp_deadline=lot.kp_deadline, procedure_type=lot.procedure_type, msp_only=lot.msp_only,
            items=tuple(ItemView(i.name, i.qty, i.okpd2) for i in ordered), evidence=dict(lot.evidence or {}),
        )


def _str(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    v = v.strip().lower()
    return None if v in ("", "unknown", "null") else v


def _int(v: Any) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def _bool(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


@dataclass(frozen=True)
class Facts:
    """What the LLM stages extracted (analyses `classify`, then `read_docs` filling the gaps)."""

    is_software: bool | None = None
    vendor: str | None = None
    payment_type: str | None = None  # prepay | postpay | mixed
    payment_days: int | None = None
    contract_format: str | None = None  # invoice_only | supplier_template | customer_template
    msp_only: bool | None = None
    kp_only: bool | None = None
    kp_validity_min_days: int | None = None
    tz_complexity: str | None = None  # simple | complex
    delivery_days: int | None = None

    @classmethod
    def from_result(cls, result: Mapping[str, Any] | None) -> Facts:
        r = result or {}
        vendor = r.get("vendor")
        return cls(
            is_software=_bool(r.get("is_software")),
            vendor=vendor.strip() if isinstance(vendor, str) and vendor.strip() else None,
            payment_type=_str(r.get("payment_type")), payment_days=_int(r.get("payment_days")),
            contract_format=_str(r.get("contract_format")), msp_only=_bool(r.get("msp_only")),
            kp_only=_bool(r.get("kp_only")), kp_validity_min_days=_int(r.get("kp_validity_min_days")),
            tz_complexity=_str(r.get("tz_complexity")), delivery_days=_int(r.get("delivery_days")),
        )

    @classmethod
    def from_analyses(cls, classify: Mapping[str, Any] | None, read_docs: Mapping[str, Any] | None) -> Facts:
        """classify wins where it knows; read_docs only fills what classify left unknown."""
        first, second = cls.from_result(classify), cls.from_result(read_docs)
        merged = {name: getattr(first, name) if getattr(first, name) is not None else getattr(second, name)
                  for name in cls.__dataclass_fields__}
        return cls(**merged)


@dataclass(frozen=True)
class ItemMatch:
    """One lot item with its match result. matched=False: the match stage has not decided yet."""

    name: str
    qty: Decimal | None
    matched: bool
    offer: Offer | None = None
    confidence: Decimal | None = None
    needs_check: bool = True


@dataclass(frozen=True)
class Check:
    code: str
    title: str
    state: str
    why: str  # short Russian phrase; non-pass ones make up the reason line
    evidence: Mapping[str, Any] | None = None
    flags: tuple[str, ...] = ()

    def to_json(self) -> dict:
        out: dict[str, Any] = {"state": self.state, "title": self.title, "why": self.why}
        if self.evidence:
            out["evidence"] = dict(self.evidence)
        if self.flags:
            out["flags"] = list(self.flags)
        return out


def hours_left(deadline: datetime | None, now: datetime) -> Decimal | None:
    if deadline is None:
        return None
    return Decimal(int((deadline - now).total_seconds())) / Decimal(3600)


# ---------------------------------------------------------------- hard filters

def hard_filters(lot: LotView, facts: Facts | None, now: datetime, cfg: RuleConfig) -> dict[str, Check]:
    f = facts or Facts()
    ev = lot.evidence
    out: dict[str, Check] = {}

    # H1
    title = "Программное обеспечение"
    names = [lot.title, *(i.name for i in lot.items)]
    codes = [i.okpd2 for i in lot.items if i.okpd2]
    soft_code = next((c for c in codes if okpd2_is_software(c)), None)
    if f.is_software is not None:
        out["H1"] = Check("H1", title, PASS if f.is_software else FAIL,
                          "ПО по классификации" if f.is_software else "не ПО по классификации")
    elif any(text_mentions_software(n) for n in names):
        out["H1"] = Check("H1", title, PASS, "в названии есть признаки ПО")
    elif soft_code:
        out["H1"] = Check("H1", title, PASS, f"ОКПД2 {soft_code}")
    elif lot.items and len(codes) == len(lot.items):
        out["H1"] = Check("H1", title, FAIL, f"не ПО: ОКПД2 {', '.join(sorted(set(codes)))}, признаков ПО нет")
    else:
        out["H1"] = Check("H1", title, UNKNOWN, "признаков ПО в названии нет, ОКПД2 не указан")

    # H2
    title = f"НМЦ до {fmt_rub(cfg.nmc_cap)}"
    cur = lot.currency.upper() if lot.currency else None
    if lot.nmc is None:
        out["H2"] = Check("H2", title, UNKNOWN, "НМЦ не раскрыта")
    elif cur not in _RUB:
        out["H2"] = Check("H2", title, UNKNOWN, f"НМЦ в валюте {lot.currency}", ev.get("nmc"))
    elif lot.nmc > cfg.nmc_cap:
        out["H2"] = Check("H2", title, FAIL, f"НМЦ {fmt_rub(lot.nmc)} выше лимита {fmt_rub(cfg.nmc_cap)}",
                          ev.get("nmc"))
    else:
        basis = {True: " с НДС", False: " без НДС", None: ""}[lot.nmc_with_vat]
        out["H2"] = Check("H2", title, PASS, f"НМЦ {fmt_rub(lot.nmc)}{basis}", ev.get("nmc"))

    # H3
    title = "Только КП, не конкурс"
    if f.kp_only is not None:
        out["H3"] = Check("H3", title, PASS if f.kp_only else FAIL,
                          "достаточно КП" if f.kp_only else "нужны документы сверх КП (конкурсная процедура)")
    elif lot.procedure_type and _KP_PROCEDURE.search(lot.procedure_type):
        out["H3"] = Check("H3", title, PASS, f"процедура: {lot.procedure_type}", ev.get("procedure_type"))
    else:
        out["H3"] = Check("H3", title, UNKNOWN, "не ясно, достаточно ли одного КП", ev.get("procedure_type"))

    # H4
    title = "Не только для МСП"
    msp = lot.msp_only if lot.msp_only is not None else f.msp_only
    if msp is None:
        out["H4"] = Check("H4", title, UNKNOWN, "не раскрыто, только ли для МСП")
    else:
        out["H4"] = Check("H4", title, FAIL if msp else PASS,
                          "закупка только для МСП" if msp else "ограничения для МСП нет", ev.get("msp_only"))

    # H5
    title = "Успеваем подготовить КП"
    left = hours_left(lot.kp_deadline, now)
    buf = cfg.deadline_buffer_hours
    if left is None:
        out["H5"] = Check("H5", title, UNKNOWN, "срок подачи не раскрыт")
    elif left <= 0:
        out["H5"] = Check("H5", title, FAIL, "дедлайн прошёл", ev.get("kp_deadline"))
    elif left <= buf:
        out["H5"] = Check("H5", title, FAIL, f"дедлайн через {_hours_text(left)}, нужен запас {buf} ч",
                          ev.get("kp_deadline"))
    else:
        out["H5"] = Check("H5", title, PASS, f"до дедлайна {_hours_text(left)}, запас {buf} ч", ev.get("kp_deadline"))
    return out


# ---------------------------------------------------------------- margin over the matched items

def build_margin(lot: LotView, items: Sequence[ItemMatch], cfg: RuleConfig) -> MarginResult:
    lines: list[PricedLine] = []
    complete = bool(items)
    for it in items:
        if it.offer is not None and it.offer.priced and it.qty is not None:
            lines.append(price_line(it.qty, it.offer, cfg.discount_for(it.offer.vendor)))
        else:
            complete = False
    return compute_margin(lines, complete=complete, nmc=lot.nmc, nmc_with_vat=lot.nmc_with_vat)


# ---------------------------------------------------------------- criteria

def _c1(f: Facts, cfg: RuleConfig, ev: Any) -> Check:
    title = "Оплата"
    if f.payment_type == "prepay":
        return Check("C1", title, PASS, "предоплата", ev)
    if f.payment_type in ("postpay", "mixed"):
        word = "постоплата" if f.payment_type == "postpay" else "частичная постоплата"
        if f.payment_days is None:
            return Check("C1", title, UNKNOWN, "срок постоплаты не раскрыт", ev)
        state = PASS if f.payment_days <= cfg.max_postpay_days else FAIL
        return Check("C1", title, state, f"{word} {plural_days(f.payment_days)}", ev)
    return Check("C1", title, UNKNOWN, "условия оплаты не раскрыты", ev)


def _c2(f: Facts, ev: Any) -> Check:
    title = "Формат договора"
    if f.contract_format == "invoice_only":
        return Check("C2", title, PASS, "оплата по счёту, без договора", ev)
    if f.contract_format == "supplier_template":
        return Check("C2", title, PASS, "договор поставщика", ev)
    if f.contract_format == "customer_template":
        return Check("C2", title, FAIL, "договор заказчика", ev)
    return Check("C2", title, UNKNOWN, "формат договора не раскрыт", ev)


def _c3(f: Facts, ev: Any) -> Check:
    title = "Сложность ТЗ"
    if f.tz_complexity == "simple":
        return Check("C3", title, PASS, "простое ТЗ", ev)
    if f.tz_complexity == "complex":
        return Check("C3", title, FAIL, "сложное ТЗ", ev)
    return Check("C3", title, UNKNOWN, "сложность ТЗ не оценена", ev)


def _c4(lot: LotView, f: Facts, now: datetime, cfg: RuleConfig) -> Check:
    title = "Время на подготовку"
    left = hours_left(lot.kp_deadline, now)
    ev = lot.evidence.get("kp_deadline")
    if left is None:
        return Check("C4", title, UNKNOWN, "срок подачи не раскрыт")
    if left < cfg.c4_min_hours:
        return Check("C4", title, FAIL, f"мало времени: до дедлайна {_hours_text(max(left, Decimal(0)))}", ev)
    if f.delivery_days is not None and f.delivery_days < cfg.min_delivery_days:
        return Check("C4", title, FAIL, f"срок поставки {plural_days(f.delivery_days)}",
                     lot.evidence.get("delivery_text"))
    tail = "" if f.delivery_days is not None else ", срок поставки не указан"
    return Check("C4", title, PASS, f"до дедлайна {_hours_text(left)}{tail}", ev)


def _c5(lot: LotView, items: Sequence[ItemMatch], margin: MarginResult, cfg: RuleConfig) -> Check:
    title = "Есть в каталоге"
    if not items:
        return Check("C5", title, UNKNOWN, "позиции лота не выделены", flags=(FLAG_SKU_CHECK,))
    missing = manual = check = unpriced = no_qty = 0
    for it in items:
        if not it.matched:
            check += 1
        elif it.offer is None:
            if it.needs_check:
                check += 1
            else:
                missing += 1
        elif it.needs_check or it.confidence is None or it.confidence < cfg.min_confidence:
            check += 1
        elif it.offer.on_request:
            manual += 1
        elif it.offer.price is None:
            unpriced += 1
        elif it.qty is None:
            no_qty += 1
    flags = tuple(f for f, n in ((FLAG_MANUAL_PRICE, manual), (FLAG_SKU_CHECK, check)) if n)
    if missing:
        return Check("C5", title, FAIL, f"нет в каталоге: {missing} поз.", flags=flags)
    parts = []
    if manual:
        parts.append(f"{FLAG_MANUAL_PRICE}: {manual} поз. по запросу")
    if check:
        parts.append(f"SKU требует проверки: {check} поз.")
    if unpriced:
        parts.append(f"нет цены в каталоге: {unpriced} поз.")
    if no_qty:
        parts.append(f"количество не указано: {no_qty} поз.")
    if parts:
        return Check("C5", title, UNKNOWN, ", ".join(parts), flags=flags)

    ex, with_vat, nmc = margin.offer_ex_vat, margin.offer_with_vat, lot.nmc
    assert ex is not None and with_vat is not None  # every item priced above
    if nmc is None:
        return Check("C5", title, UNKNOWN, "НМЦ не раскрыта, сравнить с предложением нельзя")
    ev = lot.evidence.get("nmc")
    if lot.nmc_with_vat is None:
        if with_vat <= nmc:
            return Check("C5", title, PASS, f"все позиции в каталоге, {fmt_rub(with_vat)} с НДС в пределах НМЦ", ev)
        if ex > nmc:
            return Check("C5", title, FAIL, f"предложение {fmt_rub(ex)} без НДС выше НМЦ {fmt_rub(nmc)}", ev)
        return Check("C5", title, UNKNOWN, "НДС в НМЦ не раскрыт, сравнить нельзя", ev)
    offer_total, basis = (with_vat, "с НДС") if lot.nmc_with_vat else (ex, "без НДС")
    if offer_total <= nmc:
        return Check("C5", title, PASS, f"все позиции в каталоге, {fmt_rub(offer_total)} {basis} в пределах НМЦ", ev)
    return Check("C5", title, FAIL, f"предложение {fmt_rub(offer_total)} {basis} выше НМЦ {fmt_rub(nmc)}", ev)


def criteria(lot: LotView, facts: Facts | None, items: Sequence[ItemMatch], now: datetime, cfg: RuleConfig,
             margin: MarginResult | None = None) -> dict[str, Check]:
    f = facts or Facts()
    ev = lot.evidence
    margin = margin if margin is not None else build_margin(lot, items, cfg)
    return {
        "C1": _c1(f, cfg, ev.get("payment_text")),
        "C2": _c2(f, ev.get("contract_text")),
        "C3": _c3(f, ev.get("requirements_text")),
        "C4": _c4(lot, f, now, cfg),
        "C5": _c5(lot, items, margin, cfg),
    }


# ---------------------------------------------------------------- priority and ordering

def urgency(hours: Decimal | None) -> Decimal:
    if hours is None:
        return Decimal("0")
    if hours <= 48:
        return Decimal("1")
    if hours <= 96:
        return Decimal("0.6")
    return Decimal("0.3")


def margin_score(margin: Decimal | None, cfg: RuleConfig) -> Decimal:
    if margin is None or margin <= 0:
        return Decimal("0")
    return min(Decimal("1"), margin / cfg.target_margin)


def priority(met: int, margin: Decimal | None, hours: Decimal | None, cfg: RuleConfig) -> Decimal:
    value = (cfg.weight_criteria * Decimal(met) / 5 + cfg.weight_margin * margin_score(margin, cfg)
             + cfg.weight_urgency * urgency(hours))
    return value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def rank_key(prio: Decimal | None, deadline: datetime | None, margin: Decimal | None) -> tuple:
    """Sort key, ascending: priority desc, nearest deadline, higher margin; unknowns last at each step."""
    return (
        prio is None, -(prio or 0),
        deadline is None, deadline.timestamp() if deadline else 0.0,
        margin is None, -(margin or 0),
    )


# ---------------------------------------------------------------- reason and the whole evaluation

def reason_line(crit: Mapping[str, Check], hard: Mapping[str, Check]) -> str:
    met = sum(1 for c in crit.values() if c.state == PASS)
    misses = [crit[k].why for k in CRITERIA_CODES if k in crit and crit[k].state != PASS]
    line = f"{met}/5: " + ("; ".join(misses) if misses else "все условия выполнены")
    open_hard = [hard[k].why for k in HARD_CODES if k in hard and hard[k].state == UNKNOWN]
    if open_hard:
        line += "; на проверку: " + "; ".join(open_hard)
    return line


@dataclass(frozen=True)
class ScoreResult:
    hard: dict[str, Check]
    criteria: dict[str, Check]
    met: int
    margin: MarginResult
    hours_left: Decimal | None
    priority: Decimal
    reason: str
    review_required: bool
    excluded_reason: str | None  # set on a conclusive hard fail


def evaluate(lot: LotView, facts: Facts | None, items: Sequence[ItemMatch], now: datetime,
             cfg: RuleConfig) -> ScoreResult:
    hard = hard_filters(lot, facts, now, cfg)
    margin = build_margin(lot, items, cfg)
    crit = criteria(lot, facts, items, now, cfg, margin)
    met = sum(1 for c in crit.values() if c.state == PASS)
    left = hours_left(lot.kp_deadline, now)
    fails = [hard[k].why for k in HARD_CODES if hard[k].state == FAIL]
    review = any(hard[k].state == UNKNOWN for k in HARD_CODES) or bool(crit["C5"].flags)
    return ScoreResult(
        hard=hard, criteria=crit, met=met, margin=margin, hours_left=left,
        priority=priority(met, margin.margin, left, cfg), reason=reason_line(crit, hard),
        review_required=review, excluded_reason="; ".join(fails) if fails else None,
    )


def hard_checks_json(hard: Mapping[str, Check]) -> dict:
    """`lots.hard_checks`: {"H1": state, ...} per the contract, plus `_why` {"H1": phrase} for the UI."""
    out: dict[str, Any] = {k: hard[k].state for k in HARD_CODES if k in hard}
    out["_why"] = {k: hard[k].why for k in HARD_CODES if k in hard}
    return out
