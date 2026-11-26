"""Read a rendered КП DOCX back into numbers, independently of the renderer."""

from decimal import Decimal
from pathlib import Path

from docx import Document

HEADER = ["Артикул", "Наименование", "Кол-во", "Цена, руб.", "Сумма, руб.", "В т.ч. НДС, руб."]


def _num(text: str) -> Decimal:
    text = text.strip()
    if text.lower().startswith("без ндс"):
        return Decimal("0.00")
    return Decimal(text.replace(" ", "").replace(" ", "").replace(",", "."))


def read_kp(path: Path) -> dict:
    doc = Document(str(path))
    tables = [t for t in doc.tables if [c.text.strip() for c in t.rows[0].cells] == HEADER]
    assert len(tables) == 1, "exactly one price table with the template header"
    rows = [[c.text.strip() for c in r.cells] for r in tables[0].rows[1:]]
    *lines, total = rows
    assert total[1] == "Итого"
    body = "\n".join(p.text for p in doc.paragraphs)
    for t in doc.tables:
        if t is not tables[0]:
            body += "\n" + "\n".join(c.text for r in t.rows for c in r.cells)
    return {
        "lines": [
            {"sku": r[0], "name": r[1], "qty": _num(r[2]), "price": _num(r[3]), "total": _num(r[4]),
             "vat": _num(r[5]), "vat_text": r[5]}
            for r in lines
        ],
        "total": _num(total[4]),
        "vat_total": _num(total[5]),
        "text": body,
    }
