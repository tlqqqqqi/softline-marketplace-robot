"""Builds `template.docx`: the Softline КП letter rebuilt from «Шаблон КП ПАО Софтлайн.pdf».

Run `uv run python -m mprobot.kp.template` to regenerate the committed file. Geometry follows the PDF
(A4, table 18.7 cm wide, Tahoma 9/10 for the letter, Segoe UI Light 11 for the address block,
0.5 pt black grid). Placeholders sit in single runs so the renderer can replace them in place:
{customer} {date} {payment} {delivery} {valid_until} {vat_note}; the item row is a prototype
({sku} {name} {qty} {price} {total} {vat}) cloned per line; the «Итого» row holds {grand_total} {grand_vat}.
"""

from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt

HERE = Path(__file__).resolve().parent
TEMPLATE_PATH = HERE / "template.docx"
LOGO = HERE / "assets" / "logo.jpeg"
FOOTER = HERE / "assets" / "footer.png"

LETTER_FONT = "Tahoma"
ADDRESS_FONT = "Segoe UI Light"
SIGN_FONT = "Calibri"
COL_WIDTHS_CM = (2.6, 6.89, 1.25, 2.48, 2.50, 3.00)
HEADER = ("Артикул", "Наименование", "Кол-во", "Цена, руб.", "Сумма, руб.", "В т.ч. НДС, руб.")
ITEM = ("{sku}", "{name}", "{qty}", "{price}", "{total}", "{vat}")
ITEM_ALIGN = (WD_ALIGN_PARAGRAPH.CENTER, WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.CENTER,
              WD_ALIGN_PARAGRAPH.RIGHT, WD_ALIGN_PARAGRAPH.RIGHT, WD_ALIGN_PARAGRAPH.RIGHT)
ADDRESS = (
    "119021, город Москва, ул Льва Толстого, д.",
    "5 стр. 1, этаж 3, помещ. 1, ком. №2, 2а (а-311)",
    "Т +7 495 232 00 23 | info@softline.com",
    "www.softline.ru | www.softline.com",
)


def _font(run, name: str, size: float, bold: bool = False) -> None:
    run.font.name = name
    run.font.size = Pt(size)
    run.font.bold = bold
    fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        fonts.set(qn(attr), name)


def _para(container, text: str = "", *, font=LETTER_FONT, size=10.0, bold=False, align=None,
          left_cm: float | None = None, first_cm: float | None = None):
    p = container.add_paragraph()
    pf = p.paragraph_format
    pf.space_before = Pt(0)
    pf.space_after = Pt(0)
    pf.line_spacing = 1.0
    if align is not None:
        p.alignment = align
    if left_cm is not None:
        pf.left_indent = Cm(left_cm)
    if first_cm is not None:
        pf.first_line_indent = Cm(first_cm)
    _font(p.add_run(text), font, size, bold)
    return p


def _borders(table, val: str) -> None:
    tbl_pr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), val)
        if val != "nil":
            el.set(qn("w:sz"), "4")  # 0.5 pt
            el.set(qn("w:space"), "0")
            el.set(qn("w:color"), "000000")
        borders.append(el)
    tbl_pr.append(borders)
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tbl_pr.append(layout)


def _widths(table, widths_cm) -> None:
    for row in table.rows:
        for cell, w in zip(row.cells, widths_cm, strict=True):
            cell.width = Cm(w)
    grid = table._tbl.tblGrid
    for col, w in zip(grid.findall(qn("w:gridCol")), widths_cm, strict=True):
        col.set(qn("w:w"), str(int(Cm(w).twips)))


def _cell_text(cell, text: str, *, size=9.0, bold=False, align=WD_ALIGN_PARAGRAPH.CENTER) -> None:
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    p = cell.paragraphs[0]
    p.alignment = align
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.space_before = Pt(0)
    _font(p.add_run(text), LETTER_FONT, size, bold)


def build_template(path: Path = TEMPLATE_PATH) -> Path:
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Cm(21.0), Cm(29.7)
    section.top_margin, section.bottom_margin = Cm(1.3), Cm(2.6)
    section.left_margin, section.right_margin = Cm(1.25), Cm(1.0)
    section.header_distance, section.footer_distance = Cm(0.6), Cm(0.7)
    normal = doc.styles["Normal"]
    normal.font.name = LETTER_FONT
    normal.font.size = Pt(10)
    normal.paragraph_format.space_after = Pt(0)

    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    footer.add_run().add_picture(str(FOOTER), width=Cm(13.3))

    # Letterhead: logo + address on the left, addressee on the right.
    head = doc.add_table(rows=1, cols=2)
    _borders(head, "nil")
    _widths(head, (10.5, 8.25))
    left, right = head.rows[0].cells
    logo = left.paragraphs[0]
    logo.paragraph_format.left_indent = Cm(0.25)
    logo.paragraph_format.space_after = Pt(6)
    logo.add_run().add_picture(str(LOGO), width=Cm(4.85))
    for line in ADDRESS:
        _para(left, line, font=ADDRESS_FONT, size=11, left_cm=0.25)
    right.paragraphs[0].paragraph_format.space_after = Pt(0)
    _para(right, "Куда: {customer}", align=WD_ALIGN_PARAGRAPH.RIGHT)
    _para(right, "", align=WD_ALIGN_PARAGRAPH.RIGHT)
    _para(right, "Исх. № бн от {date}.", align=WD_ALIGN_PARAGRAPH.RIGHT)

    for _ in range(4):
        _para(doc)
    _para(doc, "Уважаемый заказчик!", align=WD_ALIGN_PARAGRAPH.CENTER)
    _para(doc)
    _para(doc, "ПАО «Софтлайн» предлагает Вашему вниманию коммерческое предложение на следующих условиях:",
          first_cm=1.4)
    _para(doc)

    table = doc.add_table(rows=3, cols=6)
    _borders(table, "single")
    _widths(table, COL_WIDTHS_CM)
    for cell, text in zip(table.rows[0].cells, HEADER, strict=True):
        _cell_text(cell, text, bold=True)
    for cell, text, align in zip(table.rows[1].cells, ITEM, ITEM_ALIGN, strict=True):
        _cell_text(cell, text, align=align)
    total_row = ("", "Итого", "", "", "{grand_total}", "{grand_vat}")
    for i, (cell, text) in enumerate(zip(table.rows[2].cells, total_row, strict=True)):
        _cell_text(cell, text, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER if i < 4 else WD_ALIGN_PARAGRAPH.RIGHT)
    for row, height in zip(table.rows, (0.88, 1.1, 1.1), strict=True):
        row.height = Cm(height)
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    header_tr_pr = table.rows[0]._tr.get_or_add_trPr()
    header_tr_pr.append(OxmlElement("w:tblHeader"))  # repeat header on a second page

    _para(doc, "", size=10)
    for text in (
        "Цена указана с учетом всех налогов, сборов, и других обязательных платежей.",
        "{vat_note}",
        "Условия оплаты: {payment}.",
        "Срок поставки: {delivery}.",
        "Срок действия коммерческого предложения - до {valid_until}.",
    ):
        _para(doc, text, size=9, left_cm=1.55)

    for _ in range(8):
        _para(doc, size=10)
    _para(doc, "Бондаренко Александр", font=SIGN_FONT, size=10, left_cm=1.4)
    _para(doc, "Директор департамента", font=SIGN_FONT, size=10, left_cm=1.4)

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


if __name__ == "__main__":
    print(build_template())
