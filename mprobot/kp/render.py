"""Render a quote revision into the КП DOCX (and PDF), store the files and link them to the quote.

The document shows prices with VAT, as the template does: «Цена» = line total / qty (exact for whole
quantities, see quote.py), «Сумма» = line total, «В т.ч. НДС» = line VAT or «Без НДС» for exempt lines.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.config import Settings
from mprobot.db.models import Deal, KpFile, Lot, Quote
from mprobot.kp.pdf import PdfUnavailable, convert_to_pdf
from mprobot.kp.quote import (
    MSK,
    QuoteError,
    delivery_terms_text,
    lot_classification,
    money,
    payment_terms_text,
    quote_lines,
)
from mprobot.kp.template import TEMPLATE_PATH

log = logging.getLogger(__name__)

VAT_EXEMPT_NOTE = "НДС не облагается по позициям «Без НДС» (пп. 26 п. 2 ст. 149 НК РФ)."


@dataclass(frozen=True)
class KpLine:
    sku: str | None
    name: str
    qty: Decimal
    unit: str | None
    price: Decimal  # gross per unit
    total: Decimal
    vat: Decimal
    exempt: bool


@dataclass(frozen=True)
class KpDocument:
    customer: str | None
    issued_on: date
    valid_until: date
    payment: str
    delivery: str
    lines: list[KpLine]
    total: Decimal
    vat_total: Decimal


def fmt_money(value: Decimal) -> str:
    whole, frac = f"{money(value):.2f}".split(".")
    sign = "-" if whole.startswith("-") else ""
    digits = whole.lstrip("-")
    groups = []
    while digits:
        groups.insert(0, digits[-3:])
        digits = digits[:-3]
    return f"{sign}{' '.join(groups)},{frac}"


def fmt_qty(value: Decimal) -> str:
    value = value.normalize()
    text = f"{value:f}"
    return text.replace(".", ",")


def fmt_date(value: date) -> str:
    return value.strftime("%d.%m.%Y")


_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f",
     "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"], strict=True,
))
_LEGAL_FORMS = re.compile(r"^(ооо|оао|зао|пао|ао|ип|гбу|гку|гау|мбу|мку|мау|фгбу|фгуп|муп|гуп|нко|ано)\s+", re.I)


def _slug(text: str, limit: int) -> str:
    out = "".join(_TRANSLIT.get(ch, ch) for ch in text.lower())
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")
    return out[:limit].strip("-")


def kp_filename(platform: str, external_id: str, customer: str | None, revision: int, ext: str = "docx") -> str:
    customer_slug = _slug(_LEGAL_FORMS.sub("", (customer or "").strip()), 40) or "customer"
    ext_id = "".join(_TRANSLIT.get(ch.lower(), ch).upper() if ch.lower() in _TRANSLIT else ch for ch in external_id)
    ext_id = re.sub(r"[^A-Za-z0-9.]+", "-", ext_id).strip("-")[:60] or "lot"
    return f"KP_{_slug(platform, 30) or 'platform'}_{ext_id}_{customer_slug}_r{revision}.{ext}"


def _replace_in(element, mapping: dict[str, str]) -> None:
    for t in element.iter(qn("w:t")):
        if t.text and "{" in t.text:
            for key, value in mapping.items():
                t.text = t.text.replace("{" + key + "}", value)


def render_docx(doc: KpDocument, path: Path, template: Path = TEMPLATE_PATH) -> Path:
    if not doc.lines:
        raise QuoteError("в КП нет позиций")
    word = Document(str(template))
    table = next(t for t in word.tables if t.rows[0].cells[0].text.strip() == "Артикул")
    proto = table.rows[1]._tr
    for line in doc.lines:
        row = deepcopy(proto)
        _replace_in(row, {
            "sku": line.sku or "",
            "name": line.name,
            "qty": fmt_qty(line.qty),  # the template column has no unit
            "price": fmt_money(line.price),
            "total": fmt_money(line.total),
            "vat": "Без НДС" if line.exempt else fmt_money(line.vat),
        })
        proto.addprevious(row)
    proto.getparent().remove(proto)

    mapping = {
        "customer": doc.customer or "Заказчику",
        "date": fmt_date(doc.issued_on),
        "payment": doc.payment,
        "delivery": doc.delivery,
        "valid_until": fmt_date(doc.valid_until),
        "grand_total": fmt_money(doc.total),
        "grand_vat": fmt_money(doc.vat_total),
        "vat_note": VAT_EXEMPT_NOTE,
    }
    body = word.element.body
    if not any(line.exempt for line in doc.lines):
        for p in word.paragraphs:
            if "{vat_note}" in p.text:
                p._element.getparent().remove(p._element)
    _replace_in(body, mapping)
    path.parent.mkdir(parents=True, exist_ok=True)
    word.save(str(path))
    return path


async def build_document(session: AsyncSession, quote: Quote, *, issued_on: date | None = None) -> KpDocument:
    if quote.total_with_vat is None or quote.vat_total is None:
        raise QuoteError("КП не готово: " + (quote.note or "не все позиции оценены"))
    deal = await session.get(Deal, quote.deal_id)
    lot = await session.get(Lot, deal.lot_id)
    cls = await lot_classification(session, lot.id)
    lines = [
        KpLine(sku=ln.sku, name=ln.name, qty=ln.qty, unit=ln.unit, price=money(ln.line_total / ln.qty),
               total=ln.line_total, vat=ln.line_vat, exempt=ln.vat_mode == "exempt")
        for ln in await quote_lines(session, quote.id)
    ]
    created = quote.created_at or datetime.now(UTC)
    return KpDocument(
        customer=lot.customer_name, issued_on=issued_on or created.astimezone(MSK).date(),
        valid_until=quote.valid_until, payment=payment_terms_text(cls), delivery=delivery_terms_text(cls),
        lines=lines, total=quote.total_with_vat, vat_total=quote.vat_total,
    )


async def _store(session: AsyncSession, quote: Quote, kind: str, path: Path, data_dir: Path) -> KpFile:
    data = await asyncio.to_thread(path.read_bytes)
    row = (await session.execute(
        select(KpFile).where(KpFile.quote_id == quote.id, KpFile.kind == kind)
    )).scalar_one_or_none()
    if row is None:
        row = KpFile(quote_id=quote.id, kind=kind)
        session.add(row)
    row.path = str(path.relative_to(data_dir))
    row.sha256 = hashlib.sha256(data).hexdigest()
    row.size_bytes = len(data)
    return row


async def issue_quote(
    session: AsyncSession, quote: Quote, settings: Settings, *, pdf: bool = True, now: datetime | None = None,
) -> list[KpFile]:
    """Render DOCX (+ PDF when LibreOffice is present), store `kp_files`, mark the quote issued.

    Refuses a superseded or incomplete revision and a lot whose КП deadline has passed.
    """
    await session.refresh(quote)
    if quote.status == "superseded":
        raise QuoteError(f"ревизия {quote.revision} заменена более новой")
    deal = await session.get(Deal, quote.deal_id)
    lot = await session.get(Lot, deal.lot_id)
    now = now or datetime.now(UTC)
    if lot.kp_deadline is not None and lot.kp_deadline <= now:
        raise QuoteError("срок подачи КП истёк")
    doc = await build_document(session, quote)
    data_dir = Path(settings.data_dir)
    folder = data_dir / "kp" / str(deal.id)
    docx_path = await asyncio.to_thread(
        render_docx, doc, folder / kp_filename(lot.platform, lot.external_id, lot.customer_name, quote.revision))
    files = [await _store(session, quote, "docx", docx_path, data_dir)]
    if pdf:
        try:
            pdf_path = await asyncio.to_thread(convert_to_pdf, docx_path, folder)
            files.append(await _store(session, quote, "pdf", pdf_path, data_dir))
        except PdfUnavailable as exc:
            log.warning("КП %s r%s: PDF skipped: %s", deal.id, quote.revision, exc)
    quote.status = "issued"
    deal.kp_status = "ready"
    deal.updated_at = now
    await session.flush()
    return files
