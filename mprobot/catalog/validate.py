"""Post-pick validation: does the chosen offer agree with the request line?

Each check is three-valued (pass / fail / unknown); the verdict is fail if any check fails, else unknown if
any is unknown, else pass. An attribute the REQUEST does not state cannot be contradicted: that check passes
with a note kept in `reasons`. Unknown is for ambiguity on the offer side or a genuinely ambiguous request
("manager check", never an automatic pass). Fail is an explicit contradiction.
Checks: licence type, term (licence duration vs update/support duration), quantity band, audience
(academic offers need evidence that the BUYER is an educational institution; request wording never counts).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from mprobot.catalog.rules import band_fits, fold_yo, license_type, seat_need, term_info

Verdict = Literal["pass", "fail", "unknown"]

_TYPE_RU = {"new": "новая лицензия", "renewal": "продление", "upgrade": "переход/cross-grade",
            "support": "техподдержка", "subscription": "подписка"}
_ACADEMIC = re.compile(r"академическ|для образовательн|для учебн|education|academic", re.I)
# buyer evidence only (customer name / type), never the product wording of the request
_EDU_BUYER = re.compile(
    r"университет|школ[аеуы]?\b|колледж|институт|образовательн\w*\s+(?:учрежден|организац)|"
    r"учебн\w*\s+заведен|гимнази|лицей|техникум|училищ|детск\w*\s+сад|академи[яиюей]\b|"
    r"\b(?:ФГБОУ|ФГАОУ|ФГКОУ|ГБОУ|ГАОУ|ГКОУ|МБОУ|МАОУ|МКОУ|ГБПОУ|ГАПОУ|ГПОУ|МБДОУ|МАДОУ|МКДОУ|ГБУ ДО|СОШ|ВУЗ)\b",
    re.I)
# the request's duration is about updates/support, not the licence right itself
_SERVICE_TERM = re.compile(r"обновлен|техническ\w*\s+поддержк|техподдержк|поддержк|сопровожден|гаранти|"
                           r"support|update", re.I)
# words naming the licence right itself (the duration then is the licence term)
_RIGHT_WORD = re.compile(r"лиценз|\bправ\w*|подписк|использован|доступ|licen[cs]e|subscription", re.I)


def _duration_is_service(item_text: str, at: int | None) -> bool:
    """Does the request's duration modify updates/support rather than the licence right?

    The nearest preceding keyword decides ('право использования с техподдержкой на 2 года' -> support,
    'обновления ..., лицензия на 12 мес.' -> licence); with none before it, a service word right after the
    duration in the same clause ('на 12 месяцев обновлений') does.
    """
    if at is None:
        return False
    text = fold_yo(item_text)
    last = {"service": -1, "right": -1}
    for kind, rx in (("service", _SERVICE_TERM), ("right", _RIGHT_WORD)):
        for m in rx.finditer(text, 0, at):
            last[kind] = m.end()
    if last["service"] >= 0 or last["right"] >= 0:
        return last["service"] > last["right"]
    after = re.split(r"[,;.()]", text[at:at + 60], maxsplit=1)[0]
    return _SERVICE_TERM.search(after) is not None


@dataclass(frozen=True)
class OfferFacts:
    license_type: str | None
    term_months: int | None
    perpetual: bool
    min_qty: int | None
    max_qty: int | None
    seats: tuple[int, int] | None
    name: str = ""

    @classmethod
    def from_row(cls, row) -> OfferFacts:
        """From a CatalogSku row or a search Candidate."""
        raw = getattr(row, "raw", None) or {}
        seats = getattr(row, "seats", None) or raw.get("seats")
        perpetual = getattr(row, "perpetual", None)
        if perpetual is None:
            perpetual = bool(raw.get("perpetual"))
        return cls(license_type=row.license_type, term_months=row.term_months, perpetual=perpetual,
                   min_qty=row.min_qty, max_qty=row.max_qty, seats=tuple(seats) if seats else None,
                   name=row.name or "")


@dataclass(frozen=True)
class Check:
    verdict: Verdict
    reason: str
    note: bool = False  # a pass worth showing (the request did not state the attribute)


@dataclass(frozen=True)
class Validation:
    verdict: Verdict
    checks: dict[str, Check] = field(default_factory=dict)

    @property
    def reasons(self) -> list[str]:
        return [c.reason for c in self.checks.values() if c.verdict != "pass" or c.note]


def _months_ru(n: int) -> str:
    return f"{n} мес."


def _not_stated(what: str) -> Check:
    return Check("pass", f"{what} в заявке не указан", note=True)


def check_license_type(item_text: str, offer: OfferFacts) -> Check:
    want = license_type(item_text, default=None)
    if want is None:
        return _not_stated("тип лицензии (новая/продление/поддержка)")
    if offer.license_type is None:
        return Check("unknown", "тип лицензии позиции каталога не определён")
    if want == offer.license_type:
        return Check("pass", f"тип лицензии совпадает: {_TYPE_RU.get(want, want)}")
    return Check("fail", f"тип лицензии: в заявке {_TYPE_RU.get(want, want)}, "
                         f"в каталоге {_TYPE_RU.get(offer.license_type, offer.license_type)}")


def check_term(item_text: str, offer: OfferFacts) -> Check:
    """Licence duration and update/support duration are different rights.

    Perpetual offer: `term_months` is the update/support period. Time-limited offer: it is the licence term.
    """
    want = term_info(item_text)
    if want.months is None and not want.perpetual:
        return _not_stated("срок")
    if want.perpetual:
        if offer.perpetual:
            if want.months is None or offer.term_months == want.months:
                return Check("pass", "бессрочная лицензия, как в заявке")
            if offer.term_months is None:
                return Check("unknown", f"бессрочная лицензия; срок обновлений {_months_ru(want.months)} "
                                        f"в каталоге не указан")
            return Check("fail", f"срок обновлений: в заявке {_months_ru(want.months)}, "
                                 f"в каталоге {_months_ru(offer.term_months)}")
        if offer.term_months is not None:
            return Check("fail", f"в заявке бессрочная лицензия, в каталоге срок {_months_ru(offer.term_months)}")
        return Check("unknown", "в заявке бессрочная лицензия, срок позиции каталога не указан")
    # the request states a duration and does not ask for a perpetual right
    service = _duration_is_service(item_text, want.at)
    if offer.perpetual:
        if service:
            return Check("unknown", f"в заявке срок {_months_ru(want.months)} обновлений/поддержки, в каталоге "
                                    f"бессрочная лицензия: подтвердить, что нужна именно она")
        return Check("fail", f"в заявке лицензия на {_months_ru(want.months)}, в каталоге бессрочная лицензия")
    if offer.term_months is None:
        return Check("unknown", "срок позиции каталога не указан")
    if service and offer.license_type != "support" and not _SERVICE_TERM.search(fold_yo(offer.name)):
        # a time-limited licence: its term is the right itself, the update/support period is not stated
        return Check("unknown", f"в заявке срок {_months_ru(want.months)} обновлений/поддержки, в каталоге "
                                f"лицензия на {_months_ru(offer.term_months)} без указания срока обновлений")
    what = "срок обновлений/поддержки" if service else "срок"
    if offer.term_months == want.months:
        return Check("pass", f"{what} совпадает: {_months_ru(want.months)}")
    return Check("fail", f"{what}: в заявке {_months_ru(want.months)}, в каталоге {_months_ru(offer.term_months)}")


def check_quantity(item_text: str, qty: float | int | None, offer: OfferFacts) -> Check:
    need = seat_need(item_text, qty)
    if need is None:
        return _not_stated("количество мест")
    if offer.seats:
        lo, hi = offer.seats
        band = f"пакет на {lo if lo == hi else f'{lo}-{hi}'} мест"
    else:
        band = f"диапазон {offer.min_qty}-{offer.max_qty}"
    fits = band_fits(offer.seats, offer.min_qty, offer.max_qty, need)
    if fits is None:
        if offer.seats:
            return Check("unknown", f"{band}: в заявке количество {need} без числа мест, "
                                    f"неясно, пакеты это или места")
        return Check("unknown", "диапазон количества позиции каталога не известен")
    if fits:
        return Check("pass", f"{need} мест укладывается в {band}")
    return Check("fail", f"{need} мест не укладывается в {band}")


def check_audience(customer_text: str, offer: OfferFacts) -> Check:
    """Academic offers need buyer evidence (customer name/type); the request wording never qualifies."""
    if not _ACADEMIC.search(offer.name):
        return Check("pass", "позиция не ограничена категорией покупателя")
    if customer_text and _EDU_BUYER.search(fold_yo(customer_text)):
        return Check("pass", "академическая лицензия для образовательного заказчика")
    return Check("unknown", "академическая лицензия: нужно подтвердить, что заказчик - образовательное учреждение")


def validate_pick(item_text: str, qty: float | int | None, offer: OfferFacts,
                  *, customer_text: str = "") -> Validation:
    """`customer_text` = buyer evidence (customer name, organisation type); only it qualifies academic offers."""
    checks = {
        "license_type": check_license_type(item_text, offer),
        "term": check_term(item_text, offer),
        "quantity": check_quantity(item_text, qty, offer),
        "audience": check_audience(customer_text, offer),
    }
    verdicts = {c.verdict for c in checks.values()}
    verdict: Verdict = "fail" if "fail" in verdicts else "unknown" if "unknown" in verdicts else "pass"
    return Validation(verdict=verdict, checks=checks)
