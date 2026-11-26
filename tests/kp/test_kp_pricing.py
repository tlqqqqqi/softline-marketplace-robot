"""Pure КП arithmetic: per-line rounding, VAT modes, validity, payment text, file name."""

from datetime import date
from decimal import Decimal

import pytest

from mprobot.kp.quote import (
    LineInput,
    display_price,
    gross_unit_price,
    payment_terms_text,
    price_line,
    price_problem,
    validity,
)
from mprobot.kp.render import fmt_price, kp_filename

D = Decimal


def _line(**kw) -> LineInput:
    base = dict(position=0, lot_item_id=None, offer_id="1", sku="A", name="x", qty=D("1"), unit="шт",
                catalog_price=D("100.00"), price_includes_vat=True, vat=D("0.22"), catalog_price_at=None,
                discount_pct=None, override_price=None)
    base.update(kw)
    return LineInput(**base)


def test_exempt_licence_line():
    a = price_line(_line(qty=D("50"), catalog_price=D("3150.00"), vat=D("0")))
    assert (a.vat_mode, a.unit_price, a.line_ex_vat, a.line_vat, a.line_total) == (
        "exempt", D("3150.00"), D("157500.00"), D("0.00"), D("157500.00"))


def test_vat_included_line_rounds_half_up_per_line():
    a = price_line(_line(qty=D("3"), catalog_price=D("12345.67")))
    assert a.vat_mode == "included"
    assert (a.line_total, a.line_vat, a.line_ex_vat) == (D("37037.01"), D("6678.81"), D("30358.20"))
    assert a.unit_price == D("10119.40")  # ex VAT, informational


def test_vat_on_top_line():
    a = price_line(_line(qty=D("2"), catalog_price=D("1000.00"), price_includes_vat=False))
    assert a.vat_mode == "on_top"
    assert (a.line_ex_vat, a.line_vat, a.line_total, a.unit_price) == (
        D("2000.00"), D("440.00"), D("2440.00"), D("1000.00"))


def test_half_up_not_bankers():
    # 0.125 * 1 incl. 0 VAT: discount 50% of 0.25 -> 0.125 -> 0.13 (half up), bankers would give 0.12
    a = price_line(_line(catalog_price=D("0.25"), vat=D("0"), discount_pct=D("50")))
    assert a.line_total == D("0.13")


def test_manager_override_is_ex_vat_and_wins_over_catalog_and_discount():
    a = price_line(_line(qty=D("3"), catalog_price=D("12345.67"), discount_pct=D("10"), override_price=D("10000.00")))
    assert (a.unit_price, a.line_ex_vat, a.line_vat, a.line_total) == (
        D("10000.00"), D("30000.00"), D("6600.00"), D("36600.00"))


def test_unpriced_lines_are_none():
    assert price_line(_line(catalog_price=None)) is None
    assert price_line(_line(vat=None)) is None
    assert price_line(_line(qty=None)) is None
    # an override prices a line the catalog could not, as long as VAT is known
    assert price_line(_line(catalog_price=None, override_price=D("5.00"))).line_total == D("6.10")


@pytest.mark.parametrize(("buyer", "default", "days"), [(30, 14, 30), (7, 14, 14), (None, 14, 14)])
def test_validity_is_max_of_buyer_and_default(buyer, default, days):
    today = date(2026, 11, 27)
    assert validity(today, buyer, default) == (days, date.fromordinal(today.toordinal() + days))


def test_payment_terms_text():
    assert payment_terms_text({"payment_type": "postpay", "payment_days": 30}) == "Постоплата в течение 30 дней"
    assert payment_terms_text({"payment_type": "prepay"}) == "Предоплата"
    assert payment_terms_text({"payment_type": "mixed", "payment_days": 10}).startswith("Частичная предоплата")
    assert payment_terms_text({}) == "в соответствии с условиями закупки"


def test_filename_is_ascii_safe():
    name = kp_filename("etpgpb", "ЗК/2026-15", "ООО «Ромашка и Ко»", 2)
    assert name == "KP_etpgpb_ZK-2026-15_romashka-i-ko_r2.docx"
    assert kp_filename("x", "1", None, 1, "pdf") == "KP_x_1_customer_r1.pdf"


def test_ex_vat_override_keeps_precision_through_qty():
    # 0.03 x 100 at 22%: rounding the gross unit first would give 4.00 gross / 3.28 ex VAT
    a = price_line(_line(qty=D("100"), catalog_price=None, override_price=D("0.03")))
    assert (a.unit_price, a.line_ex_vat, a.line_vat, a.line_total) == (D("0.03"), D("3.00"), D("0.66"), D("3.66"))


def test_fractional_qty_line_and_displayed_unit_price():
    line = _line(qty=D("0.5"), catalog_price=D("0.01"))
    a = price_line(line)
    assert a.line_total == D("0.01")  # 0.005 half up
    assert display_price(gross_unit_price(line), line.qty, a.line_total) == D("0.01")  # not 0.01 / 0.5 = 0.02


def test_displayed_unit_price_gains_digits_to_stay_consistent():
    line = _line(qty=D("100"), catalog_price=None, override_price=D("0.03"))
    a = price_line(line)
    price = display_price(gross_unit_price(line), line.qty, a.line_total)
    assert price == D("0.0366")
    assert (price * line.qty).quantize(D("0.01")) == a.line_total
    assert fmt_price(price) == "0,0366"
    assert fmt_price(D("1234.5")) == "1\u00a0234,50"  # grouped with a no-break space


def test_unknown_vat_basis_is_unpriced_unless_overridden():
    assert price_line(_line(price_includes_vat=None)) is None
    a = price_line(_line(price_includes_vat=None, override_price=D("10.00"), qty=D("2")))
    assert (a.line_ex_vat, a.line_vat, a.line_total) == (D("20.00"), D("4.40"), D("24.40"))
    # a 0% line has no basis question
    assert price_line(_line(price_includes_vat=None, vat=D("0"))).line_total == D("100.00")
    assert price_problem(_line(price_includes_vat=None)) == "A: не известно, включён ли НДС в цену"
