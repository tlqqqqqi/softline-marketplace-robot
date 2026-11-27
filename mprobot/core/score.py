"""Hard filters H1-H5, fit criteria C1-C5, priority, ordering and the reason line. Script only.

Every check is three-valued: pass / fail / unknown. Unknown is never guessed into pass or fail.

Hard filters (any fail -> excluded; any unknown -> manager review, no automatic КП):
- H1 software: the LLM verdict (`is_software`) when known; else software words in the title or
  item names, or a software ОКПД2 -> pass; a VALID ОКПД2 on every item, none software and no words
  -> fail; otherwise unknown. Codes are stripped and must match NN[.NN[.NN[.NNN]]]; placeholders
  (00...) and junk count as absent.
- H2 НМЦ <= cap (settings, inclusive), RUB or currency not stated; other currency -> unknown.
- H3 КП only: only extracted evidence (`kp_only` from classify or read_docs) decides; a procedure
  name such as «Запрос котировок» alone stays unknown (it may still ask for more than a КП).
- H4 not МСП-only: the lot field, else the LLM `msp_only`; else unknown. СберB2B lots (raw feed `sberb2b`):
  also the card's raw `is_smp`/`msp_only`, read with the lot field before the LLM (a structured True is never
  overridden by an LLM False); nothing says МСП-only -> pass (small-volume purchases are open to any
  supplier; МСП-only restrictions belong to 223-ФЗ competitive procedures, ст. 3.4, not run there).
- H5 deadline strictly later than now + buffer (settings, 24 h).

Criteria (met = count of pass):
- C1 payment: prepay pass; postpay or mixed with days <= 7 pass, > 7 fail, days unknown -> unknown.
- C2 contract: invoice_only / supplier_template pass, customer_template fail, else unknown.
- C3 ТЗ complexity: simple pass, complex fail; none / unknown -> unknown (no ТЗ is not a plus).
- C4 time: >= 48 h to the deadline and delivery term (if stated) >= 2 days -> pass; shorter -> fail;
  deadline unknown -> unknown.
- C5 catalogue fit: every item matched with confidence >= 0.8 and not flagged for check, priced
  (price > 0, not on request), qty > 0, and the offer total within НМЦ on the same VAT basis. A
  conclusive «not in catalogue» or an offer above НМЦ -> fail. On-request prices -> unknown + flag
  «ручная цена»; unpriceable lines -> unknown + «проверка SKU»; store VAT not stated -> flag
  «проверка НДС» (review, no automatic КП). НМЦ VAT basis unknown: offer with VAT <= НМЦ -> pass,
  offer ex VAT > НМЦ -> fail, else unknown. Store price basis unknown: the comparison runs under
  both readings (VAT included / on top) and decides only when they agree. НМЦ not in RUB -> unknown.
  List price above НМЦ but our cost after the vendor discount within it (both bases known) -> pass,
  «цена каталога выше НМЦ - КП по НМЦ», informational flag: the КП is priced down to the НМЦ.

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

from mprobot.core.margin import (
    MarginResult,
    Offer,
    PricedLine,
    cap_to_nmc,
    compute_margin,
    price_line,
    vendor_key,
)
from mprobot.core.queries import okpd2_is_software, text_mentions_software
from mprobot.core.rule_config import RuleConfig

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
MANUAL_RESTORE = "возвращено вручную"  # a hard fail a manager overrode
HARD_CODES = ("H1", "H2", "H3", "H4", "H5")
CRITERIA_CODES = ("C1", "C2", "C3", "C4", "C5")
FLAG_MANUAL_PRICE = "ручная цена"
FLAG_SKU_CHECK = "проверка SKU"
FLAG_VAT_CHECK = "проверка НДС"
# informational: shown with C5, never sends the deal to review nor blocks an automatic КП
FLAG_PRICE_TIER = "тир по количеству вне прайса - проверьте цену"
FLAG_NMC_CAPPED = "цена снижена до НМЦ"
INFO_FLAGS = frozenset({FLAG_PRICE_TIER, FLAG_NMC_CAPPED})
SBERB2B_FEED = "sberb2b"

_RUB = {None, "RUB", "RUR"}
_OKPD2 = re.compile(r"^\d{2}(\.\d{1,2}(\.\d{1,2}(\.\d{3})?)?)?$")
PAYMENT_TYPES = frozenset({"prepay", "postpay", "mixed"})
CONTRACT_FORMATS = frozenset({"invoice_only", "supplier_template", "customer_template"})
TZ_COMPLEXITIES = frozenset({"simple", "complex", "none"})


def okpd2_norm(code: Any) -> str | None:
    """A valid ОКПД2 code (stripped) or None for absent, placeholder or junk values."""
    if not isinstance(code, str):
        return None
    code = code.strip().rstrip(".")
    if not _OKPD2.match(code) or code.startswith("00"):
        return None
    return code


def _rub(currency: str | None) -> bool:
    return (currency.strip().upper() if currency and currency.strip() else None) in _RUB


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
    items_incomplete: bool = False  # the source listed more items than were read (`raw["goods_incomplete"]`)
    feed: str | None = None  # raw["feed"] (e.g. sberb2b)
    raw_msp_only: bool | None = None  # raw is_smp / msp_only (read for СберB2B only)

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
            items_incomplete=_incomplete(lot),
            **_raw_fields(getattr(lot, "raw", None)),
        )

    @classmethod
    def from_row(cls, lot: Any, items: Sequence[Any]) -> LotView:
        ordered = sorted(items, key=lambda i: i.position)
        return cls(
            title=lot.title, nmc=lot.nmc, nmc_with_vat=lot.nmc_with_vat, currency=lot.currency,
            kp_deadline=lot.kp_deadline, procedure_type=lot.procedure_type, msp_only=lot.msp_only,
            items=tuple(ItemView(i.name, i.qty, i.okpd2) for i in ordered), evidence=dict(lot.evidence or {}),
            items_incomplete=_incomplete(lot),
            **_raw_fields(getattr(lot, "raw", None)),
        )


def _incomplete(lot: Any) -> bool:
    raw = getattr(lot, "raw", None)
    return isinstance(raw, Mapping) and raw.get("goods_incomplete") is True


def _raw_fields(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, Mapping) else {}
    feed = raw.get("feed")
    msp = next((v for v in (raw.get("is_smp"), raw.get("msp_only")) if isinstance(v, bool)), None)
    return {"feed": feed if isinstance(feed, str) else None, "raw_msp_only": msp}


def _str(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    v = v.strip().lower()
    return None if v in ("", "unknown", "null") else v


def _enum(v: Any, allowed: frozenset[str]) -> str | None:
    v = _str(v)
    return v if v in allowed else None


def _int(v: Any) -> int | None:
    """A non-negative whole number, else None (counts of days)."""
    out: int | None = None
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        out = v
    elif isinstance(v, float) and v.is_integer():
        out = int(v)
    elif isinstance(v, str) and v.strip().isdigit():
        out = int(v.strip())
    return out if out is not None and out >= 0 else None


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
            payment_type=_enum(r.get("payment_type"), PAYMENT_TYPES), payment_days=_int(r.get("payment_days")),
            contract_format=_enum(r.get("contract_format"), CONTRACT_FORMATS), msp_only=_bool(r.get("msp_only")),
            kp_only=_bool(r.get("kp_only")), kp_validity_min_days=_int(r.get("kp_validity_min_days")),
            tz_complexity=_enum(r.get("tz_complexity"), TZ_COMPLEXITIES), delivery_days=_int(r.get("delivery_days")),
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
    tier_out_of_band: bool = False  # the nearest quantity band of the right offer (`catalog.tier`): check the price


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
    codes = [c for i in lot.items if (c := okpd2_norm(i.okpd2))]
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
        out["H1"] = Check("H1", title, UNKNOWN, "признаков ПО в названии нет, ОКПД2 не указан или некорректен")

    # H2
    title = f"НМЦ до {fmt_rub(cfg.nmc_cap)}"
    if lot.nmc is None:
        out["H2"] = Check("H2", title, UNKNOWN, "НМЦ не раскрыта")
    elif not _rub(lot.currency):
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
    else:
        proc = f" (процедура: {lot.procedure_type})" if lot.procedure_type else ""
        out["H3"] = Check("H3", title, UNKNOWN, f"не ясно, достаточно ли одного КП{proc}", ev.get("procedure_type"))

    # H4
    title = "Не только для МСП"
    sber = lot.feed == SBERB2B_FEED
    structured = lot.msp_only
    if sber and lot.raw_msp_only is not None:  # the card's own flag; a restriction on either side wins
        structured = True if True in (structured, lot.raw_msp_only) else (
            structured if structured is not None else lot.raw_msp_only)
    msp = structured if structured is not None else f.msp_only  # structured fields before the LLM
    if sber and msp is None:
        out["H4"] = Check("H4", title, PASS, "СберB2B: закупка малого объёма, открыта любым поставщикам",
                          {"source": "card"})
    elif msp is None:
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

def _priceable(it: ItemMatch) -> bool:
    return it.offer is not None and it.offer.priced and it.qty is not None and it.qty > 0


def build_margin(lot: LotView, items: Sequence[ItemMatch], cfg: RuleConfig,
                 vendor_vat: Mapping[str, Decimal] | None = None) -> MarginResult:
    """Lines for the priceable items; a non-RUB НМЦ is not compared (no headroom)."""
    vv = {k: Decimal(v) for raw, v in (vendor_vat or {}).items() if (k := vendor_key(raw)) is not None}
    lines: list[PricedLine] = []
    alt: list[PricedLine] = []
    complete = bool(items)
    for it in items:
        offer, qty = it.offer, it.qty
        if offer is None or qty is None or not _priceable(it):
            complete = False
            continue
        disc = cfg.discount_for(offer.vendor)
        lines.append(price_line(qty, offer, disc, vv))
        alt.append(price_line(qty, offer, disc, vv, includes=False))
    nmc = lot.nmc if _rub(lot.currency) else None
    result = compute_margin(lines, complete=complete, nmc=nmc, nmc_with_vat=lot.nmc_with_vat, alt_lines=alt)
    return cap_to_nmc(result, nmc, lot.nmc_with_vat)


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


def _nmc_verdict(ex: Decimal, with_vat: Decimal, nmc: Decimal, nmc_with_vat: bool | None) -> tuple[str, str]:
    """C5 state and phrase for one reading of the offer totals."""
    if nmc_with_vat is None:
        if with_vat <= nmc:
            return PASS, f"{fmt_rub(with_vat)} с НДС в пределах НМЦ"
        if ex > nmc:
            return FAIL, f"предложение {fmt_rub(ex)} без НДС выше НМЦ {fmt_rub(nmc)}"
        return UNKNOWN, "НДС в НМЦ не раскрыт, сравнить нельзя"
    total, basis = (with_vat, "с НДС") if nmc_with_vat else (ex, "без НДС")
    if total <= nmc:
        return PASS, f"{fmt_rub(total)} {basis} в пределах НМЦ"
    return FAIL, f"предложение {fmt_rub(total)} {basis} выше НМЦ {fmt_rub(nmc)}"


def _c5(lot: LotView, items: Sequence[ItemMatch], margin: MarginResult, cfg: RuleConfig) -> Check:
    title = "Есть в каталоге"
    if not items:
        return Check("C5", title, UNKNOWN, "позиции лота не выделены", flags=(FLAG_SKU_CHECK,))
    missing = manual = check = unpriced = no_qty = 0
    tiered = sum(1 for it in items if it.matched and it.offer is not None and it.tier_out_of_band)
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
        elif it.offer.price is None or it.offer.price <= 0:
            unpriced += 1
        elif it.qty is None or it.qty <= 0:
            no_qty += 1
    flags = tuple(f for f, n in ((FLAG_MANUAL_PRICE, manual), (FLAG_SKU_CHECK, check + unpriced + no_qty),
                                 (FLAG_VAT_CHECK, int(margin.vat_inferred)), (FLAG_PRICE_TIER, tiered),
                                 (FLAG_NMC_CAPPED, int(margin.capped_to_nmc))) if n)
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
    if lot.items_incomplete:  # lines beyond the ones read are unknown: no verdict, the manager checks the list
        parts.append("позиции лота прочитаны не полностью")
        flags = tuple(dict.fromkeys((*flags, FLAG_SKU_CHECK)))
    if parts or not margin.complete or not margin.scenarios:
        return Check("C5", title, UNKNOWN, ", ".join(parts) or "предложение не рассчитано", flags=flags)

    nmc, ev = lot.nmc, lot.evidence.get("nmc")
    if nmc is None:
        return Check("C5", title, UNKNOWN, "НМЦ не раскрыта, сравнить с предложением нельзя", flags=flags)
    if not _rub(lot.currency):
        return Check("C5", title, UNKNOWN, f"НМЦ в валюте {lot.currency}, сравнить нельзя", ev, flags)
    if margin.capped_to_nmc:
        verdicts = [(PASS, "цена каталога выше НМЦ - КП по НМЦ")]
    else:
        verdicts = [_nmc_verdict(ex, with_vat, nmc, lot.nmc_with_vat) for ex, with_vat in margin.scenarios]
    states = {state for state, _ in verdicts}
    if len(states) > 1:
        return Check("C5", title, UNKNOWN, "НДС в цене каталога не указан, сравнить с НМЦ нельзя", ev, flags)
    state, phrase = verdicts[0]
    if state == PASS:
        tier = f" (тир вне прайса - проверьте цену: {tiered} поз.)" if tiered else ""
        phrase = f"все позиции в каталоге{tier}, {phrase}"
    return Check("C5", title, state, phrase, ev, flags)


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
             cfg: RuleConfig, vendor_vat: Mapping[str, Decimal] | None = None,
             waived: frozenset[str] = frozenset()) -> ScoreResult:
    """`vendor_vat`: vendor-level VAT stated by the catalog (`margin.vendor_vat_from_rows`).
    `waived`: hard checks a manager overrode («вернуть в сделки»): their fail stays a fail on the deal but does
    not exclude; such a lot always goes to review (no automatic КП)."""
    hard = hard_filters(lot, facts, now, cfg)
    margin = build_margin(lot, items, cfg, vendor_vat)
    crit = criteria(lot, facts, items, now, cfg, margin)
    met = sum(1 for c in crit.values() if c.state == PASS)
    left = hours_left(lot.kp_deadline, now)
    fails = [hard[k].why for k in HARD_CODES if hard[k].state == FAIL and k not in waived]
    overridden = [hard[k].why for k in HARD_CODES if hard[k].state == FAIL and k in waived]
    review = (any(hard[k].state == UNKNOWN for k in HARD_CODES) or bool(set(crit["C5"].flags) - INFO_FLAGS)
              or bool(overridden))
    reason = reason_line(crit, hard)
    if overridden:
        reason += f"; {MANUAL_RESTORE}: " + "; ".join(overridden)
    return ScoreResult(
        hard=hard, criteria=crit, met=met, margin=margin, hours_left=left,
        priority=priority(met, margin.margin, left, cfg), reason=reason,
        review_required=review, excluded_reason="; ".join(fails) if fails else None,
    )


def hard_checks_json(hard: Mapping[str, Check], waived: frozenset[str] = frozenset()) -> dict:
    """`lots.hard_checks`: {"H1": state, ...} per the contract, plus `_why` {"H1": phrase} for the UI and
    `_manual` [codes] for fails a manager overrode (they stay fails, shown as «возвращено вручную»)."""
    out: dict[str, Any] = {k: hard[k].state for k in HARD_CODES if k in hard}
    out["_why"] = {k: hard[k].why for k in HARD_CODES if k in hard}
    manual = [k for k in HARD_CODES if k in hard and k in waived and hard[k].state == FAIL]
    if manual:
        out["_manual"] = manual
    return out
