"""Three yes / no / unknown chips of the deal page «Дополнительные условия», for every platform.

Source order: the lot card where the platform states the flag (`lots.raw["card_conditions"]`, written by the
adapter as {key: {value: bool, quote: str}}; СберB2B today), else the last read of the documents - a condition
quote that says it in so many words, or (extra requirements only) the ТЗ complexity flags backed by their quote.
Nothing found stays «не раскрыто»: a chip is never guessed from silence.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

YES, NO, UNKNOWN = "yes", "no", "unknown"
CARD_CONDITIONS_KEY = "card_conditions"


@dataclass(frozen=True)
class Spec:
    key: str
    label: str
    hint: str  # the tooltip: what «да» means for the manager
    yes: tuple[re.Pattern, ...]
    no: tuple[re.Pattern, ...]  # checked first: a negation also contains the positive words


def _rx(*parts: str) -> tuple[re.Pattern, ...]:
    return tuple(re.compile(p, re.I) for p in parts)


_GAP = r"[^.;]{0,80}"
_DELIVERY = r"(доставк|транспортн)"
_NOT_NEEDED = r"не\s+(требу|предусмотр|нужн|производ|осуществля|выполня)"
_EXTRA = r"(монтаж|пусконалад|обучени|выезд)"
SPECS: tuple[Spec, ...] = (
    Spec("delivery_included", "Доставка включена",
         "Цена КП должна включать доставку до заказчика: заложите её в стоимость.",
         yes=_rx(rf"(включ|учтен|учитыва|входит){_GAP}{_DELIVERY}",
                 rf"{_DELIVERY}{_GAP}(включ|учтен|входит|за\s+сч[её]т\s+(поставщика|исполнителя)"
                 rf"|силами\s+(поставщика|исполнителя))"),
         no=_rx(rf"{_DELIVERY}{_GAP}(не\s+включ|не\s+входит|не\s+учтен|оплачива\w*\s+отдельно"
                rf"|за\s+сч[её]т\s+(заказчика|покупателя))",
                rf"(не\s+включ|не\s+входит|не\s+учтен){_GAP}{_DELIVERY}", r"самовывоз",
                rf"{_DELIVERY}{_GAP}{_NOT_NEEDED}", rf"без\s+{_DELIVERY}")),
    Spec("no_counter_terms", "Без встречных условий",
         "Заказчик принимает КП только на своих условиях: встречные условия поставщика не рассматриваются.",
         yes=_rx(rf"встречн{_GAP}(не\s+допуска|не\s+принима|не\s+рассматрива|запрещ)",
                 rf"(не\s+допуска|не\s+принима|не\s+рассматрива){_GAP}встречн", r"без\s+встречн",
                 r"только\s+на\s+условиях\s+заказчика"),
         no=()),
    Spec("extra_requirements", "Дополнительные требования",
         "Есть требования сверх перечня позиций: работы на месте, обучение, интеграция, доработка, сертификаты.",
         yes=_rx(r"сертификат\w*[^.;]{0,40}(фстэк|фсб)", r"(монтаж|пусконаладк|выезд\w*\s+специалист)",
                 r"обучени\w*\s+(персонала|сотрудников|пользователей)"),
         # a negated requirement («монтаж не требуется», «без монтажа») is «нет», never «да»
         no=_rx(rf"{_EXTRA}\w*{_GAP}{_NOT_NEEDED}", rf"(без|{_NOT_NEEDED}\w*)\s+(\w+\s+){{0,2}}{_EXTRA}")),
)
# counter terms: «no» means the documents expressly allow them; checked only after the «yes» patterns
_COUNTER_ALLOWED = _rx(rf"встречн{_GAP}(допуска|принима|рассматрива|вправе|могут)",
                       rf"(вправе|может|могут){_GAP}встречн")
_SUPPLIER_DELIVERS = re.compile(r"способ получения: доставка поставщиком")
TZ_FLAGS = ("onsite_work", "training", "integration", "custom_development", "extra_requirements_over_5_pages")


@dataclass(frozen=True)
class Flag:
    key: str
    label: str
    hint: str
    state: str  # yes | no | unknown
    source: str | None = None  # card | docs
    quote: str | None = None
    source_name: str | None = None
    source_url: str | None = None


def _str(v: Any) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _card(spec: Spec, raw: Mapping[str, Any]) -> Flag | None:
    cc = raw.get(CARD_CONDITIONS_KEY)
    entry = cc.get(spec.key) if isinstance(cc, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get("value"), bool):
        return None
    if spec.key == "delivery_included" and entry["value"] and _SUPPLIER_DELIVERS.match(_str(entry.get("quote")) or ""):
        return None  # an older СберB2B card value: delivery by the supplier says nothing about the price
    return Flag(spec.key, spec.label, spec.hint, YES if entry["value"] else NO, "card", _str(entry.get("quote")))


def _quoted(result: Mapping[str, Any]) -> list[dict]:
    return [c for c in result.get("conditions") or [] if isinstance(c, dict) and _str(c.get("quote"))]


def _search(spec: Spec, conditions: list[dict], patterns: tuple[re.Pattern, ...], state: str) -> Flag | None:
    for c in conditions:
        quote = _str(c["quote"])
        if any(p.search(quote) for p in patterns):
            return Flag(spec.key, spec.label, spec.hint, state, "docs", quote, _str(c.get("name")),
                        _str(c.get("url")))
    return None


def _tz(spec: Spec, result: Mapping[str, Any]) -> Flag | None:
    if result.get("status") != "ok":
        return None
    facts = result.get("facts") if isinstance(result.get("facts"), dict) else {}
    for q in result.get("quotes") or []:
        if (isinstance(q, dict) and q.get("field") in TZ_FLAGS and facts.get(q["field"]) is True
                and _str(q.get("quote"))):
            return Flag(spec.key, spec.label, spec.hint, YES, "docs", _str(q["quote"]), _str(q.get("name")),
                        _str(q.get("url")))
    if all(facts.get(f) is False for f in TZ_FLAGS):
        return Flag(spec.key, spec.label, spec.hint, NO, "docs")
    return None


def _docs(spec: Spec, result: Mapping[str, Any]) -> Flag | None:
    conditions = _quoted(result)
    if spec.key == "extra_requirements":  # one real requirement outweighs another one negated
        plain = [c for c in conditions if not any(p.search(c["quote"]) for p in spec.no)]
        found = _search(spec, plain, spec.yes, YES) or _search(spec, conditions, spec.no, NO)
    else:
        found = _search(spec, conditions, spec.no, NO) or _search(spec, conditions, spec.yes, YES)
    if found is None and spec.key == "no_counter_terms":
        found = _search(spec, conditions, _COUNTER_ALLOWED, NO)
    if found is None and spec.key == "extra_requirements":
        found = _tz(spec, result)
    return found


def derive(raw: Mapping[str, Any] | None, read_result: Mapping[str, Any] | None) -> list[Flag]:
    """The three chips in display order. `read_result` is the newest read_docs analysis result of this lot
    version (or None when the documents were not read)."""
    raw = raw if isinstance(raw, Mapping) else {}
    result = read_result if isinstance(read_result, Mapping) else {}
    return [_card(s, raw) or _docs(s, result) or Flag(s.key, s.label, s.hint, UNKNOWN) for s in SPECS]
