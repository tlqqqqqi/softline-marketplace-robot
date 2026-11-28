"""Render a quote revision into the КП DOCX (and PDF), store the files and link them to the quote.

The document shows prices with VAT, as the template does: «Цена» = the line's gross unit price from its
snapshots (2 dp, more digits only when needed so that price x qty gives the sum), «Сумма» = line total,
«В т.ч. НДС» = line VAT or «Без НДС» for exempt lines.

Issue is two-phase: render into a fresh staging directory, then, under the Lot -> Deal -> Quote locks,
re-check that the revision is still the latest, not stale or superseded, built from the current lot
version, (automatic revisions) that every line keeps its verified match and a complete snapshot, and
that the КП deadline has not passed by a clock read after the last query; only then move the files
into an immutable per-attempt directory (`kp/<deal>/r<revision>-<attempt>/`) and write `kp_files` and the statuses.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from docx import Document
from docx.oxml.ns import qn
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.catalog.load import ON_REQUEST_SKU_PREFIX
from mprobot.config import Settings
from mprobot.core.clock import lot_clock
from mprobot.db.models import Deal, KpFile, Lot, Quote
from mprobot.kp.pdf import PdfUnavailable, convert_to_pdf
from mprobot.kp.quote import (
    MSK,
    QuoteError,
    auto_gate,
    auto_line_problems,
    below_cost_problem,
    current_cost,
    current_quote,
    delivery_terms_text,
    display_price,
    gross_unit_price,
    line_input,
    lock_deal,
    lot_classification,
    money,
    nmc_cap_problems,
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


def _group(text: str) -> str:
    whole, frac = text.split(".")
    sign = "-" if whole.startswith("-") else ""
    digits = whole.lstrip("-")
    groups = []
    while digits:
        groups.insert(0, digits[-3:])
        digits = digits[:-3]
    return f"{sign}{' '.join(groups)},{frac}"


def fmt_money(value: Decimal) -> str:
    return _group(f"{money(value):.2f}")


def fmt_price(value: Decimal) -> str:
    """A unit price: 2 dp, or as many as it carries (see quote.display_price)."""
    places = max(2, -value.normalize().as_tuple().exponent)
    return _group(f"{value:.{places}f}")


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


_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def xml_safe(text: str) -> str:
    """Drop characters XML 1.0 cannot carry (lxml refuses them); markup itself is escaped by lxml."""
    return _XML_INVALID.sub("", text)


def _replace_in(element, mapping: dict[str, str]) -> None:
    """One pass per text node: known placeholders of the TEMPLATE text only; inserted text is never rescanned."""
    def sub(m: re.Match) -> str:
        return xml_safe(mapping[m.group(1)]) if m.group(1) in mapping else m.group(0)

    for t in element.iter(qn("w:t")):
        if t.text and "{" in t.text:
            t.text = _PLACEHOLDER.sub(sub, t.text)


def render_docx(doc: KpDocument, path: Path, template: Path = TEMPLATE_PATH) -> Path:
    if not doc.lines:
        raise QuoteError("в КП нет позиций")
    word = Document(str(template))
    body = word.element.body
    if not any(line.exempt for line in doc.lines):
        for p in word.paragraphs:
            if "{vat_note}" in p.text:
                p._element.getparent().remove(p._element)
    # letter placeholders first, while the item row is still the bare prototype (its keys are left alone)
    _replace_in(body, {
        "customer": doc.customer or "Заказчику",
        "date": fmt_date(doc.issued_on),
        "payment": doc.payment,
        "delivery": doc.delivery,
        "valid_until": fmt_date(doc.valid_until),
        "grand_total": fmt_money(doc.total),
        "grand_vat": fmt_money(doc.vat_total),
        "vat_note": VAT_EXEMPT_NOTE,
    })
    table = next(t for t in word.tables if t.rows[0].cells[0].text.strip() == "Артикул")
    proto = table.rows[1]._tr
    for line in doc.lines:
        row = deepcopy(proto)
        _replace_in(row, {
            "sku": "" if (line.sku or "").startswith(ON_REQUEST_SKU_PREFIX) else (line.sku or ""),
            "name": line.name,
            "qty": fmt_qty(line.qty),  # the template column has no unit
            "price": fmt_price(line.price),
            "total": fmt_money(line.total),
            "vat": "Без НДС" if line.exempt else fmt_money(line.vat),
        })
        proto.addprevious(row)
    proto.getparent().remove(proto)
    path.parent.mkdir(parents=True, exist_ok=True)
    word.save(str(path))
    return path


async def build_document(session: AsyncSession, quote: Quote, *, issued_on: date | None = None) -> KpDocument:
    if quote.total_with_vat is None or quote.vat_total is None:
        raise QuoteError("КП не готово: " + (quote.note or "не все позиции оценены"))
    deal = await session.get(Deal, quote.deal_id)
    lot = await session.get(Lot, deal.lot_id)
    cls = await lot_classification(session, lot.id, quote.lot_hash)
    lines = []
    for ln in await quote_lines(session, quote.id):
        gross = gross_unit_price(line_input(ln))
        price = display_price(gross, ln.qty, ln.line_total) if gross is not None else money(ln.line_total / ln.qty)
        lines.append(KpLine(sku=ln.sku, name=ln.name, qty=ln.qty, unit=ln.unit, price=price, total=ln.line_total,
                            vat=ln.line_vat, exempt=ln.vat_mode == "exempt"))
    created = quote.created_at or datetime.now(UTC)
    return KpDocument(
        customer=lot.customer_name, issued_on=issued_on or lot_clock(lot, created).astimezone(MSK).date(),
        valid_until=quote.valid_until, payment=payment_terms_text(cls), delivery=delivery_terms_text(cls),
        lines=lines, total=quote.total_with_vat, vat_total=quote.vat_total,
    )


async def _store(
    session: AsyncSession, quote: Quote, kind: str, path: Path, data_dir: Path, existing: dict[str, KpFile],
) -> KpFile:
    data = await asyncio.to_thread(path.read_bytes)
    row = existing.get(kind)
    if row is None:
        row = KpFile(quote_id=quote.id, kind=kind)
        session.add(row)
    row.path = str(path.relative_to(data_dir))
    row.sha256 = hashlib.sha256(data).hexdigest()
    row.size_bytes = len(data)
    return row


def _utcnow() -> datetime:
    return datetime.now(UTC)


REFUSED = "не выпущено: "


def _with_refusal(note: str | None, reason: str) -> str:
    """The draft's note with the latest refusal reason (an earlier refusal is replaced, not stacked)."""
    kept = [part for part in (note or "").split("; ") if part and not part.startswith(REFUSED)]
    return "; ".join([*kept, REFUSED + reason])


async def _check_issuable(session: AsyncSession, quote: Quote, deal: Deal, lot: Lot, settings: Settings) -> None:
    await session.refresh(quote)
    if quote.status == "superseded":
        raise QuoteError(f"ревизия {quote.revision} заменена более новой")
    if quote.status == "stale":
        raise QuoteError(f"ревизия {quote.revision} устарела: закупка изменилась")
    latest = await current_quote(session, quote.deal_id)
    if latest is None or latest.id != quote.id:
        raise QuoteError(f"ревизия {quote.revision} заменена более новой")
    if quote.lot_hash != lot.content_hash:
        raise QuoteError(f"закупка изменилась после расчёта ревизии {quote.revision}: пересчитайте КП")
    lines = await quote_lines(session, quote.id)
    cost = await current_cost(session, settings, [line_input(ln) for ln in lines])
    if quote.source == "auto":
        auto_gate(deal)
        problems = await auto_line_problems(session, quote)
        problems += nmc_cap_problems(deal, lot, quote.total_ex_vat, quote.total_with_vat, cost)
        if problems:
            raise QuoteError("автоматическое КП не выпущено: " + "; ".join(problems))
    else:
        overridden = any(ln.override_price is not None for ln in lines)
        below = below_cost_problem(cost, quote.total_ex_vat, overridden)
        if below:
            raise QuoteError(below)


def kp_clock(lot: Lot, now: datetime) -> datetime:
    """The moment the КП is judged and dated at (`core.clock.lot_clock`): the replay clock for a retro lot."""
    return lot_clock(lot, now)


def _check_deadline(lot: Lot, now: datetime) -> None:
    now = kp_clock(lot, now)
    if lot.kp_deadline is not None and lot.kp_deadline <= now:
        raise QuoteError("срок подачи КП истёк")


async def issue_quote(
    session: AsyncSession, quote: Quote, settings: Settings, *, pdf: bool = True,
    clock: Callable[[], datetime] = _utcnow, progress: Callable[[str], Awaitable[None]] | None = None,
) -> list[KpFile]:
    """Render DOCX (+ PDF when LibreOffice is present), store `kp_files`, mark the quote issued.

    Refuses a stale, superseded, not-latest or incomplete revision, one built from an older lot version,
    an automatic one whose deal is no longer 5/5 or whose lines lost their verified match or a complete
    price/qty/VAT snapshot, and a lot whose КП deadline has passed. Everything is checked before rendering
    and again under the Lot -> Deal -> Quote locks; the deadline uses a `clock()` read after the last
    query, right before publishing. A refused revision keeps its status and gets the reason in `note`
    (flushed; kept when the caller commits). Does not commit. `progress("docx")` / `progress("pdf")` is
    awaited once each file is rendered (the deal page progress).
    """
    try:
        return await _issue(session, quote, settings, pdf=pdf, clock=clock, progress=progress)
    except QuoteError as exc:
        quote.note = _with_refusal(quote.note, str(exc))
        await session.flush()
        raise


async def _issue(
    session: AsyncSession, quote: Quote, settings: Settings, *, pdf: bool, clock: Callable[[], datetime],
    progress: Callable[[str], Awaitable[None]] | None = None,
) -> list[KpFile]:
    deal = await session.get(Deal, quote.deal_id, populate_existing=True)
    lot = await session.get(Lot, deal.lot_id, populate_existing=True)
    await _check_issuable(session, quote, deal, lot, settings)
    _check_deadline(lot, clock())
    doc = await build_document(session, quote)
    data_dir = Path(settings.data_dir)
    folder = data_dir / "kp" / str(deal.id)
    staging = folder / f".staging-{uuid4().hex}"
    try:
        docx_path = await asyncio.to_thread(
            render_docx, doc, staging / kp_filename(lot.platform, lot.external_id, lot.customer_name, quote.revision))
        rendered = [("docx", docx_path)]
        if progress is not None:
            await progress("docx")
        if pdf:
            try:
                rendered.append(("pdf", await asyncio.to_thread(convert_to_pdf, docx_path, staging)))
                if progress is not None:
                    await progress("pdf")
            except PdfUnavailable as exc:
                log.warning("КП %s r%s: PDF skipped: %s", deal.id, quote.revision, exc)

        deal, lot = await lock_deal(session, quote.deal_id)  # Lot -> Deal -> Quote
        await _check_issuable(session, quote, deal, lot, settings)
        existing = {f.kind: f for f in (await session.execute(
            select(KpFile).where(KpFile.quote_id == quote.id))).scalars()}
        now = clock()  # after the last query: nothing awaited on the DB between this and publication
        _check_deadline(lot, now)
        final = folder / f"r{quote.revision}-{uuid4().hex[:12]}"
        for extra in set(staging.iterdir()) - {path for _kind, path in rendered}:
            shutil.rmtree(extra, ignore_errors=True) if extra.is_dir() else extra.unlink(missing_ok=True)
        os.replace(staging, final)  # the whole revision appears at once, or not at all
        try:
            files = [await _store(session, quote, kind, final / path.name, data_dir, existing)
                     for kind, path in rendered]
            quote.status = "issued"
            deal.kp_status = "ready"
            deal.updated_at = now
            await session.flush()
        except BaseException:
            shutil.rmtree(final, ignore_errors=True)
            raise
        remove_on_rollback(session, final)
        return files
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def remove_on_rollback(session: AsyncSession, path: Path) -> None:
    """Delete `path` unless the transaction that published it and every enclosing one commit, so files on
    disk never outlive their kp_files rows. A released SAVEPOINT also fires `after_commit`, so the cleanup
    stays armed until the outermost transaction ends: committed - forget the path; rolled back or closed
    without a commit (at any level of the chain) - delete it."""
    sync = session.sync_session
    published_in = sync.get_nested_transaction() or sync.get_transaction()
    chain = []
    tx = published_in
    while tx is not None:
        chain.append(tx)
        tx = tx.parent

    live = [True]  # listeners stay attached (removing one while the event dispatches is not allowed)
    committed: list = []

    def on_commit(sess) -> None:  # fires for a SAVEPOINT release too; the committing tx is still current
        tx = sess.get_nested_transaction() or sess.get_transaction()
        if live[0] and any(tx is t for t in chain):
            committed.append(tx)

    def on_end(_sess, tx) -> None:
        if not live[0] or not any(tx is t for t in chain):
            return
        if not any(tx is t for t in committed):
            shutil.rmtree(path, ignore_errors=True)
            live[0] = False
        elif tx.parent is None:
            live[0] = False

    event.listen(sync, "after_commit", on_commit)
    event.listen(sync, "after_transaction_end", on_end)


def reconcile_orphans(data_dir: Path, referenced: set[str], *, older_than_seconds: float = 1800,
                      now: float | None = None) -> list[Path]:
    """Remove revision directories (`kp/<deal>/r*-*`, `.staging-*`) that no kp_files row points into and that
    are older than `older_than_seconds` (left by a crash between publishing and the commit).
    `referenced`: kp_files paths relative to data_dir. Returns the removed directories."""
    import time

    now = time.time() if now is None else now
    keep = {Path(p).parent for p in referenced}
    removed = []
    root = Path(data_dir) / "kp"
    if not root.is_dir():
        return removed
    for deal_dir in root.iterdir():
        if not deal_dir.is_dir():
            continue
        for rev_dir in deal_dir.iterdir():
            if not rev_dir.is_dir() or not (rev_dir.name.startswith("r") or rev_dir.name.startswith(".staging-")):
                continue
            if rev_dir.relative_to(data_dir) in keep or now - rev_dir.stat().st_mtime < older_than_seconds:
                continue
            shutil.rmtree(rev_dir, ignore_errors=True)
            removed.append(rev_dir)
    return removed


async def reconcile_kp_files(
    session: AsyncSession, settings: Settings, *, older_than_seconds: float = 1800,
) -> list[Path]:
    """`reconcile_orphans` against the kp_files rows in the database."""
    paths = set((await session.execute(select(KpFile.path))).scalars())
    return await asyncio.to_thread(reconcile_orphans, Path(settings.data_dir), paths,
                                   older_than_seconds=older_than_seconds)
