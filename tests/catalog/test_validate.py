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


def test_unstated_request_attributes_give_unknown_not_pass():
    v = validate_pick("Kaspersky Endpoint Security для бизнеса Расширенный", None,
                      offer(seats=None, min_qty=None, max_qty=None))
    assert v.verdict == "unknown"
    assert {k for k, c in v.checks.items() if c.verdict == "unknown"} == {"license_type", "term", "quantity"}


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
                         OfferFacts.from_row(rows["KL4210RASDQ"])).verdict == "pass"
    v = validate_pick(KES, 180, OfferFacts.from_row(rows["KL4210RASDS"]))  # Лицензия Base = new, not renewal
    assert v.verdict == "fail" and v.checks["license_type"].verdict == "fail"
