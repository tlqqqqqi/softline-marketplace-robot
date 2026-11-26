"""Post-pick validation: does the chosen offer agree with the request line?

Each check is three-valued (pass / fail / unknown) like the hard filters; the verdict is fail if any check
fails, else unknown if any is unknown, else pass. Unknown means "manager check", never an automatic pass.
Checks: licence type, term, quantity band, audience (academic offers need an educational buyer).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from mprobot.catalog.rules import band_fits, license_type, requested_seats, term_info

Verdict = Literal["pass", "fail", "unknown"]

_TYPE_RU = {"new": "новая лицензия", "renewal": "продление", "upgrade": "переход/cross-grade",
            "support": "техподдержка", "subscription": "подписка"}
_ACADEMIC = re.compile(r"академическ|для образовательн|для учебн|education|academic", re.I)
_EDU_BUYER = re.compile(r"образовательн|учебн|школ|университет|институт|колледж|академи|гимнази|лицей|"
                        r"вуз|education|academic|детск\w* сад", re.I)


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


@dataclass(frozen=True)
class Validation:
    verdict: Verdict
    checks: dict[str, Check] = field(default_factory=dict)

    @property
    def reasons(self) -> list[str]:
        return [c.reason for c in self.checks.values() if c.verdict != "pass"]


def _months_ru(n: int) -> str:
    return f"{n} мес."


def check_license_type(item_text: str, offer: OfferFacts) -> Check:
    want = license_type(item_text, default=None)
    if want is None:
        return Check("unknown", "в заявке не указан тип лицензии (новая/продление/поддержка)")
    if offer.license_type is None:
        return Check("unknown", "тип лицензии позиции каталога не определён")
    if want == offer.license_type:
        return Check("pass", f"тип лицензии совпадает: {_TYPE_RU.get(want, want)}")
    return Check("fail", f"тип лицензии: в заявке {_TYPE_RU.get(want, want)}, "
                         f"в каталоге {_TYPE_RU.get(offer.license_type, offer.license_type)}")


def check_term(item_text: str, offer: OfferFacts) -> Check:
    want = term_info(item_text)
    if want.months is None and not want.perpetual:
        return Check("unknown", "в заявке не указан срок")
    if want.months is not None:
        if offer.term_months == want.months:
            return Check("pass", f"срок совпадает: {_months_ru(want.months)}")
        if offer.term_months is not None:
            return Check("fail", f"срок: в заявке {_months_ru(want.months)}, "
                                 f"в каталоге {_months_ru(offer.term_months)}")
        if offer.perpetual:
            return Check("unknown", f"в заявке срок {_months_ru(want.months)}, в каталоге бессрочная лицензия")
        return Check("unknown", "срок позиции каталога не указан")
    # the request asks for a perpetual licence
    if offer.perpetual:
        return Check("pass", "бессрочная лицензия, как в заявке")
    if offer.term_months is not None:
        return Check("fail", f"в заявке бессрочная лицензия, в каталоге срок {_months_ru(offer.term_months)}")
    return Check("unknown", "в заявке бессрочная лицензия, срок позиции каталога не указан")


def check_quantity(item_text: str, qty: float | int | None, offer: OfferFacts) -> Check:
    need = requested_seats(item_text, qty)
    fits = band_fits(offer.seats, offer.min_qty, offer.max_qty, need)
    if offer.seats:
        lo, hi = offer.seats
        band = f"{lo}" if lo == hi else f"{lo}-{hi}"
        band = f"пакет на {band} мест"
    else:
        band = f"диапазон {offer.min_qty}-{offer.max_qty}"
    if fits is None:
        return Check("unknown", "количество в заявке или диапазон позиции каталога не известны")
    if fits:
        return Check("pass", f"{need} мест укладывается в {band}")
    return Check("fail", f"{need} мест не укладывается в {band}")


def check_audience(item_text: str, offer: OfferFacts) -> Check:
    if not _ACADEMIC.search(offer.name):
        return Check("pass", "позиция не ограничена категорией покупателя")
    if _EDU_BUYER.search(item_text):
        return Check("pass", "академическая лицензия для образовательного заказчика")
    return Check("unknown", "академическая лицензия: нужно подтвердить, что заказчик - образовательное учреждение")


def validate_pick(item_text: str, qty: float | int | None, offer: OfferFacts,
                  *, customer_text: str = "") -> Validation:
    """`customer_text` (e.g. the customer name) helps the audience check; it is optional."""
    checks = {
        "license_type": check_license_type(item_text, offer),
        "term": check_term(item_text, offer),
        "quantity": check_quantity(item_text, qty, offer),
        "audience": check_audience(f"{item_text} {customer_text}", offer),
    }
    verdicts = {c.verdict for c in checks.values()}
    verdict: Verdict = "fail" if "fail" in verdicts else "unknown" if "unknown" in verdicts else "pass"
    return Validation(verdict=verdict, checks=checks)
