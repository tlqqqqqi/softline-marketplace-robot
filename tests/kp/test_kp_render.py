"""DOCX rendering: placeholders are substituted once and hostile text cannot break the document."""

from datetime import date
from decimal import Decimal

from kp_docx_reader import read_kp

from mprobot.kp.render import KpDocument, KpLine, render_docx

D = Decimal


def _doc(customer: str, name: str = "Лицензия") -> KpDocument:
    return KpDocument(
        customer=customer, issued_on=date(2026, 11, 27), valid_until=date(2026, 12, 27),
        payment="Предоплата", delivery="в течение 5 дней",
        lines=[KpLine(sku="A-1", name=name, qty=D("2"), unit="шт", price=D("12.20"), total=D("24.40"),
                      vat=D("4.40"), exempt=False)],
        total=D("24.40"), vat_total=D("4.40"),
    )


def test_inserted_text_is_not_expanded_and_control_chars_are_dropped(tmp_path):
    path = render_docx(_doc("ООО «{grand_total}\x0bПлюс»", name="Пакет {customer} {price}"), tmp_path / "kp.docx")
    kp = read_kp(path)
    assert "ООО «{grand_total}Плюс»" in kp["text"]
    assert kp["lines"][0]["name"] == "Пакет {customer} {price}"
    assert kp["total"] == D("24.40") and kp["vat_total"] == D("4.40")
