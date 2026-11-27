from pathlib import Path

import pytest
from sqlalchemy import select

from mprobot.catalog.load import load_catalog
from mprobot.catalog.validate import OfferFacts, validate_pick
from mprobot.db.models import CatalogSku

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "catalog"

DRWEB = ("Продление права использования ПО Доктор Веб Desktop Security Suite (Комплексная защита + ЦУ) "
         "на 67 рабочих мест, 12 мес.")
KES = "Kaspersky Endpoint Security для бизнеса – Расширенный Plus, продление лицензии на 24 месяца, 180 узлов"


def offer(**kw) -> OfferFacts:
    base = dict(license_type="renewal", term_months=12, perpetual=False, min_qty=1, max_qty=1, seats=(67, 67))
    return OfferFacts(**{**base, **kw})


def test_right_offer_passes_every_check():
    v = validate_pick(DRWEB, 1, offer())
    assert v.verdict == "pass"
    assert {k: c.verdict for k, c in v.checks.items()} == {"license_type": "pass", "term": "pass", "quantity": "pass",
                                                           "audience": "pass"}


@pytest.mark.parametrize("change, failed", [
    (dict(seats=(50, 50)), "quantity"),
    (dict(term_months=24), "term"),
    (dict(license_type="new"), "license_type"),
])
def test_wrong_band_term_or_type_fails_with_reason(change, failed):
    v = validate_pick(DRWEB, 1, offer(**change))
    assert v.verdict == "fail"
    assert v.checks[failed].verdict == "fail" and v.checks[failed].reason
    assert any(failed_reason for failed_reason in v.reasons)


def test_band_offer_checks_min_max_against_seats():
    band = offer(license_type="renewal", term_months=24, seats=None, min_qty=150, max_qty=249)
    assert validate_pick(KES, 180, band).verdict == "pass"
    small = offer(license_type="renewal", term_months=24, seats=None, min_qty=10, max_qty=14)
    v = validate_pick(KES, 180, small)
    assert v.verdict == "fail" and "180" in v.checks["quantity"].reason


def test_unstated_request_attributes_pass_with_a_note():
    v = validate_pick("Kaspersky Endpoint Security для бизнеса Расширенный", None,
                      offer(seats=None, min_qty=None, max_qty=None))
    assert v.verdict == "pass"
    assert all(v.checks[k].verdict == "pass" and v.checks[k].note for k in ("license_type", "term", "quantity"))
    assert any("срок" in r for r in v.reasons) and len(v.reasons) == 3


def test_request_without_term_passes_a_12_month_offer():
    v = validate_pick("Продление Kaspersky Endpoint Security, 180 узлов", 180,
                      offer(term_months=12, seats=None, min_qty=150, max_qty=249))
    assert v.checks["term"].verdict == "pass" and v.verdict == "pass"


def test_one_year_request_fails_a_perpetual_offer():
    perpetual = offer(license_type="new", term_months=None, perpetual=True, seats=None, min_qty=1, max_qty=9999)
    v = validate_pick("Лицензия СКЗИ КриптоПро CSP 5.0 на 1 год", 20, perpetual)
    assert v.verdict == "fail" and v.checks["term"].verdict == "fail"


def test_renewal_request_fails_a_new_offer():
    v = validate_pick("Продление лицензии Dr.Web на 67 ПК, 12 мес.", 1, offer(license_type="new"))
    assert v.verdict == "fail" and v.checks["license_type"].verdict == "fail"


def test_perpetual_offer_with_12_months_of_updates_is_not_a_12_month_licence():
    # RED OS: 'Бессрочная лицензия ... Включает 1 год гарантии (уровень обновлений 1)'
    redos = offer(license_type="new", term_months=12, perpetual=True, seats=None, min_qty=1, max_qty=9999)
    v = validate_pick("Лицензия РЕД ОС Рабочая станция сроком на 12 месяцев", 10, redos)
    assert v.checks["term"].verdict == "fail"
    # the request speaks about updates/support: cannot tell which right is meant
    v = validate_pick("РЕД ОС Рабочая станция с обновлениями на 12 месяцев", 10, redos)
    assert v.checks["term"].verdict == "unknown"
    # and vice versa: a perpetual request with 12 months of updates vs a 12-month subscription
    sub = offer(license_type="new", term_months=12, perpetual=False, seats=None, min_qty=1, max_qty=9999)
    v = validate_pick("РЕД ОС бессрочная лицензия с обновлениями на 12 мес.", 10, sub)
    assert v.checks["term"].verdict == "fail"
    assert validate_pick("РЕД ОС бессрочная лицензия с обновлениями на 12 мес.", 10, redos).checks[
        "term"].verdict == "pass"
    v = validate_pick("РЕД ОС бессрочная лицензия с обновлениями на 24 мес.", 10, redos)
    assert v.checks["term"].verdict == "fail"


def test_requested_seat_interval_must_be_covered_by_the_band():
    text = "Kaspersky Endpoint Security продление на 24 месяца, 150-249 узлов"
    capped = offer(term_months=24, seats=None, min_qty=100, max_qty=150)
    assert validate_pick(text, 1, capped).checks["quantity"].verdict == "fail"
    full = offer(term_months=24, seats=None, min_qty=150, max_qty=249)
    assert validate_pick(text, 1, full).checks["quantity"].verdict == "pass"


def test_order_quantity_is_not_a_package_size():
    # 1 package of 'на 67 ПК' ordered, the line states no seat count: cannot tell, never a fail
    pkg = offer(seats=(67, 67))
    assert validate_pick("Продление Dr.Web Desktop Security Suite, 12 мес.", 1, pkg).checks[
        "quantity"].verdict == "unknown"


@pytest.mark.parametrize("customer, verdict", [
    ("", "unknown"),
    ("ООО «Ромашка»", "unknown"),
    ("ФГБОУ ВО «Московский государственный университет»", "pass"),
    ("МБОУ СОШ № 5 г. Тулы", "pass"),
    ("ГБПОУ «Колледж связи № 54»", "pass"),
    ("Муниципальное бюджетное образовательное учреждение", "pass"),
])
def test_academic_eligibility_comes_from_buyer_evidence_only(customer, verdict):
    academic = offer(name="Kaspersky ... Продление академической лицензии", seats=(67, 67))
    item = DRWEB + " (академическая лицензия, для образовательных учреждений)"
    assert validate_pick(item, 1, academic, customer_text=customer).checks["audience"].verdict == verdict


def test_perpetual_request():
    csp = "СКЗИ КриптоПро CSP 5.0 на одном рабочем месте (бессрочная лицензия)"
    perpetual = offer(license_type="new", term_months=None, perpetual=True, seats=None, min_qty=1, max_qty=9999)
    assert validate_pick(csp, 20, perpetual).verdict == "pass"
    yearly = offer(license_type="new", term_months=12, perpetual=False, seats=None, min_qty=1, max_qty=9999)
    v = validate_pick(csp, 20, yearly)
    assert v.verdict == "fail" and v.checks["term"].verdict == "fail"


async def test_validates_a_loaded_catalog_row(db_session):
    await load_catalog(db_session, [FIX / "offers.jsonl.gz"], FIX / "families.jsonl.gz")
    rows = {r.sku: r for r in (await db_session.execute(
        select(CatalogSku).where(CatalogSku.sku.in_(["LBW-BC-12M-67-B3", "LBW-BC-12M-50-B3", "KL4210RASDQ",
                                                     "KL4210RASDR", "KL4210RASDS"])))).scalars()}
    assert validate_pick(DRWEB, 1, OfferFacts.from_row(rows["LBW-BC-12M-67-B3"])).verdict == "pass"
    assert validate_pick(DRWEB, 1, OfferFacts.from_row(rows["LBW-BC-12M-50-B3"])).verdict == "fail"
    assert validate_pick(KES, 180, OfferFacts.from_row(rows["KL4210RASDR"])).verdict == "pass"
    academic = validate_pick(KES, 180, OfferFacts.from_row(rows["KL4210RASDQ"]))
    assert academic.verdict == "unknown" and academic.checks["audience"].verdict == "unknown"
    assert validate_pick(KES + " для образовательного учреждения", 180,
                         OfferFacts.from_row(rows["KL4210RASDQ"])).verdict == "unknown"
    assert validate_pick(KES, 180, OfferFacts.from_row(rows["KL4210RASDQ"]),
                         customer_text="ФГАОУ ВО «Уральский федеральный университет»").verdict == "pass"
    v = validate_pick(KES, 180, OfferFacts.from_row(rows["KL4210RASDS"]))  # Лицензия Base = new, not renewal
    assert v.verdict == "fail" and v.checks["license_type"].verdict == "fail"


def test_update_period_is_not_a_licence_term():
    text = "Kaspersky Endpoint Security, обновления на 12 месяцев, 180 узлов"
    licence = offer(license_type="renewal", term_months=12, seats=None, min_qty=150, max_qty=249,
                    name="Kaspersky Endpoint Security продление лицензии на 12 мес.")
    assert validate_pick(text, 180, licence).checks["term"].verdict == "unknown"
    support = offer(license_type="support", term_months=12, seats=None, min_qty=1, max_qty=9999,
                    name="Сертификат на техническую поддержку, 1 год")
    assert validate_pick(text, 180, support).checks["term"].verdict == "pass"
    assert validate_pick(text, 180, offer(license_type="support", term_months=24, seats=None, min_qty=1,
                                          max_qty=9999, name="Техподдержка 2 года")).checks["term"].verdict == "fail"


def test_licence_term_with_support_compares_with_an_offer_naming_its_support():
    text = ("ОС РЕД ОС, Рабочая станция, право использования с технической поддержкой стандартного уровня "
            "на 2 года")
    redos = offer(license_type="new", term_months=24, seats=None, min_qty=1, max_qty=9999,
                  name="РЕД ОС Рабочая станция, с технической поддержкой стандартного уровня на 2 года")
    assert validate_pick(text, 15, redos).checks["term"].verdict == "pass"
    licence = "Kaspersky Endpoint Security, электронная лицензия на 24 месяца"
    assert validate_pick(licence, 1, offer(term_months=24, seats=None, min_qty=1, max_qty=9999)).checks[
        "term"].verdict == "pass"


def test_explicit_single_seat_is_compared_with_a_package():
    pkg = offer(seats=(67, 67))
    assert validate_pick("Продление Dr.Web Desktop Security Suite на 1 узел, 12 мес.", 1, pkg).checks[
        "quantity"].verdict == "fail"
