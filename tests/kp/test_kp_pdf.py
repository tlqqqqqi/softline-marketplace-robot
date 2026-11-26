"""DOCX -> PDF through headless LibreOffice. Runs inside the worker image; skipped where soffice is absent."""

from datetime import date
from decimal import Decimal

import pytest
from pypdf import PdfReader

from mprobot.kp.pdf import PdfUnavailable, convert_to_pdf, soffice_binary
from mprobot.kp.render import KpDocument, KpLine, render_docx

D = Decimal


def _doc() -> KpDocument:
    return KpDocument(
        customer="ООО «Ромашка»", issued_on=date(2026, 11, 27), valid_until=date(2026, 12, 27),
        payment="Постоплата в течение 30 дней", delivery="в течение 10 дней",
        lines=[KpLine(sku="KL4867RAQFR", name="Kaspersky Endpoint Security для бизнеса", qty=D("50"), unit="лицензия",
                      price=D("3150.00"), total=D("157500.00"), vat=D("0.00"), exempt=True)],
        total=D("157500.00"), vat_total=D("0.00"),
    )


def test_missing_soffice_is_a_typed_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert soffice_binary() is None
    with pytest.raises(PdfUnavailable):
        convert_to_pdf(tmp_path / "x.docx", tmp_path)


@pytest.mark.skipif(soffice_binary() is None, reason="LibreOffice not installed (runs in the worker image)")
def test_pdf_has_cyrillic_text(tmp_path):
    docx = render_docx(_doc(), tmp_path / "kp.docx")
    pdf = convert_to_pdf(docx, tmp_path)
    assert pdf.exists() and pdf.suffix == ".pdf"
    text = " ".join(page.extract_text() for page in PdfReader(pdf).pages)
    assert "Уважаемый заказчик" in text
    assert "Ромашка" in text
    assert "157" in text and "Итого" in text


def test_an_old_pdf_left_in_place_is_not_accepted(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "soffice"
    exe.write_text("#!/bin/sh\nexit 0\n")  # "succeeds" without writing anything
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    docx = render_docx(_doc(), tmp_path / "out" / "kp.docx")
    (tmp_path / "out" / "kp.pdf").write_bytes(b"%PDF-old")
    with pytest.raises(PdfUnavailable, match="new"):
        convert_to_pdf(docx, tmp_path / "out")
