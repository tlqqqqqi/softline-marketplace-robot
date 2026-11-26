"""LotCandidate: the one normalised record every platform plugin emits."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from mprobot.core.models import DocRef, Evidence, LotCandidate, LotItem, content_hash

MSK = timezone(timedelta(hours=3))


def _lot(**kw) -> LotCandidate:
    base = dict(
        platform="fixture",
        external_id="A-1",
        url="https://example.test/lot/1",
        title="Лицензии Kaspersky",
        nmc=Decimal("120000.00"),
        nmc_with_vat=True,
        kp_deadline=datetime(2026, 12, 1, 18, 0, tzinfo=MSK),
        items=[LotItem(name="Kaspersky Endpoint Security", qty=Decimal("10"), unit="шт")],
        evidence={"nmc": "НМЦ: 120 000,00 руб. с НДС"},
    )
    base.update(kw)
    return LotCandidate(**base)


def test_datetimes_are_normalised_to_utc():
    lot = _lot()
    assert lot.kp_deadline.tzinfo is UTC
    assert lot.kp_deadline == datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def test_naive_datetime_is_rejected():
    with pytest.raises(ValueError, match="tz-aware"):
        _lot(published_at=datetime(2026, 12, 1, 10, 0))


def test_money_must_be_decimal_not_float():
    with pytest.raises(TypeError, match="Decimal"):
        _lot(nmc=120000.0)
    with pytest.raises(TypeError, match="Decimal"):
        _lot(items=[LotItem(name="x", qty=Decimal(1), unit_price=10.5)])


def test_unknown_fields_default_to_none():
    lot = LotCandidate(platform="fixture", external_id="1", url="https://e.test/1", title="t")
    for name in ("customer_name", "customer_inn", "region", "nmc", "nmc_with_vat", "kp_deadline",
                 "msp_only", "payment_text", "contract_text", "procedure_type", "published_at"):
        assert getattr(lot, name) is None, name
    assert lot.items == () and lot.docs == ()


def test_required_identity_fields():
    with pytest.raises(ValueError):
        _lot(external_id="")
    with pytest.raises(ValueError):
        _lot(platform="")


def test_frozen_and_collections_become_tuples():
    lot = _lot(docs=[DocRef(name="ТЗ.docx", url="https://example.test/tz.docx")])
    assert isinstance(lot.items, tuple) and isinstance(lot.docs, tuple)
    with pytest.raises(FrozenInstanceError):
        lot.title = "other"  # type: ignore[misc]


def test_string_evidence_becomes_listing_evidence():
    lot = _lot()
    ev = lot.evidence["nmc"]
    assert isinstance(ev, Evidence)
    assert ev.quote == "НМЦ: 120 000,00 руб. с НДС"
    assert ev.source == "listing"


def test_evidence_capture_time_must_be_aware():
    with pytest.raises(ValueError):
        Evidence(quote="q", captured_at=datetime(2026, 1, 1))


def test_content_hash_ignores_raw_and_evidence_but_not_material_fields():
    lot = _lot()
    h = content_hash(lot)
    assert content_hash(replace(lot, raw={"anything": 1}, evidence={"nmc": "other quote"})) == h
    assert content_hash(replace(lot, nmc=Decimal("120000.01"))) != h
    assert content_hash(replace(lot, items=(LotItem(name="Dr.Web", qty=Decimal(10)),))) != h
    assert content_hash(replace(lot, kp_deadline=lot.kp_deadline + timedelta(hours=1))) != h


def test_content_hash_is_stable_for_equal_decimals():
    assert content_hash(_lot(nmc=Decimal("100.0"))) == content_hash(_lot(nmc=Decimal("100.00")))


def test_money_and_qty_are_quantized():
    lot = _lot(nmc=Decimal("100.005"), items=[LotItem(name="x", qty=Decimal("1.23456"), unit_price=Decimal("9.999"))])
    assert lot.nmc == Decimal("100.01") and str(lot.nmc) == "100.01"
    assert lot.items[0].qty == Decimal("1.235") and lot.items[0].unit_price == Decimal("10.00")


@pytest.mark.parametrize("bad", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("sNaN")])
def test_non_finite_numbers_are_rejected(bad):
    with pytest.raises(ValueError, match="finite"):
        _lot(nmc=bad)
    with pytest.raises(ValueError, match="finite"):
        LotItem(name="x", qty=bad)


def test_unknown_currency_stays_none():
    lot = LotCandidate(platform="fixture", external_id="1", url="https://e.test/1", title="t")
    assert lot.currency is None
