"""Quote revisions on a real DB: mixed-VAT quote, price edit -> revision 2, both DOCX match API totals."""

import asyncio
import hashlib
import re
import stat
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from kp_docx_reader import read_kp
from pypdf import PdfReader
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

import mprobot.kp.render as render
from mprobot.config import Settings
from mprobot.db.models import Analysis, CatalogSku, Deal, KpFile, Lot, LotItem, Match, Platform, Quote
from mprobot.kp.pdf import soffice_binary
from mprobot.kp.quote import QuoteConflict, QuoteError, create_quote, edit_prices, quote_out
from mprobot.kp.render import fmt_money, issue_quote

D = Decimal
TODAY = date(2026, 11, 27)


async def _seed(session, *, deadline=None, met=5, needs_check=False, platform="etpgpb") -> int:
    session.add(Platform(name=platform, title="ЭТП ГПБ", transport="direct"))
    await session.flush()
    lot = Lot(platform=platform, external_id="ZK-15", url="https://x/15", title="Лицензии",
              customer_name="ООО «Ромашка»", content_hash="h1",
              kp_deadline=deadline or datetime.now(UTC) + timedelta(days=3))
    session.add(lot)
    await session.flush()
    items = [
        LotItem(lot_id=lot.id, position=0, name="Антивирус на 50 ПК", qty=D("50"), unit="лицензия"),
        LotItem(lot_id=lot.id, position=1, name="Техподдержка", qty=D("3"), unit="шт"),
        LotItem(lot_id=lot.id, position=2, name="Сертификат", qty=D("2"), unit="шт"),
    ]
    session.add_all(items)
    session.add_all([
        CatalogSku(offer_id="o1", sku="KL4867RAQFR", sku_norm="KL4867RAQFR", name="Kaspersky Endpoint Security 50 Node",
                   price=D("3150.00"), vat=D("0"), price_includes_vat=True),
        CatalogSku(offer_id="o2", sku="SUP-1", sku_norm="SUP1", name="Техническая поддержка Стандарт",
                   price=D("12345.67"), vat=D("0.22"), price_includes_vat=True),
        CatalogSku(offer_id="o3", sku="CRT-2", sku_norm="CRT2", name="Сертификат на обновления",
                   price=D("1000.00"), vat=D("0.22"), price_includes_vat=False),
    ])
    await session.flush()
    for item, offer in zip(items, ("o1", "o2", "o3"), strict=True):
        session.add(Match(lot_item_id=item.id, offer_id=offer, confidence=D("0.95"), method="article",
                          needs_check=needs_check and offer == "o2"))
    session.add_all([
        Analysis(lot_id=lot.id, task="classify", prompt_version="v1", lot_hash="h1",
                 result={"payment_type": "postpay", "payment_days": 30, "kp_validity_min_days": 30}),
        Analysis(lot_id=lot.id, task="read_docs", prompt_version="v1", lot_hash="h1",
                 result={"delivery_days": 10, "payment_days": None}),
    ])
    deal = Deal(lot_id=lot.id, met=met)
    session.add(deal)
    await session.flush()
    return deal.id


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, _env_file=None)


async def test_mixed_vat_quote_revisions_and_docx(db_session, settings):
    deal_id = await _seed(db_session)

    q1 = await create_quote(db_session, deal_id, settings, today=TODAY)
    out1 = await quote_out(db_session, q1)
    assert (out1.revision, out1.source) == (1, "auto")
    assert [ln.vat_mode for ln in out1.lines] == ["exempt", "included", "on_top"]
    assert [ln.line_total for ln in out1.lines] == [D("157500.00"), D("37037.01"), D("2440.00")]
    assert (out1.total_with_vat, out1.vat_total, out1.total_ex_vat) == (D("196977.01"), D("7118.81"), D("189858.20"))
    assert (out1.validity_days, out1.valid_until) == (30, date(2026, 12, 27))
    assert out1.lines[0].catalog_price == D("3150.00") and out1.lines[0].sku == "KL4867RAQFR"

    files1 = await issue_quote(db_session, q1, settings, pdf=False)
    docx1 = settings.data_dir / next(f.path for f in files1 if f.kind == "docx")
    assert docx1.name == "KP_etpgpb_ZK-15_romashka_r1.docx"

    q2 = await edit_prices(db_session, deal_id, {1: D("10000.00")}, settings, base_revision=1, created_by="jury",
                           today=TODAY)
    files2 = await issue_quote(db_session, q2, settings, pdf=False)
    out2 = await quote_out(db_session, q2)
    assert (out2.revision, out2.source) == (2, "manager")
    assert out2.lines[1].override_price == D("10000.00")
    assert out2.lines[1].catalog_price == D("12345.67")  # snapshot kept
    assert (out2.total_with_vat, out2.vat_total, out2.total_ex_vat) == (D("196540.00"), D("7040.00"), D("189500.00"))

    await db_session.refresh(q1)
    assert q1.status == "superseded" and q2.status == "issued"
    assert (await quote_out(db_session, q1)).status == "superseded"
    deal = await db_session.get(Deal, deal_id)
    assert deal.kp_status == "ready"
    assert {f.kind for f in files2} == {"docx"}

    docx2 = settings.data_dir / next(f.path for f in files2 if f.kind == "docx")
    assert docx2.name.endswith("_r2.docx") and docx1.exists()
    for path, out in ((docx1, out1), (docx2, out2)):
        doc = read_kp(path)
        assert doc["total"] == out.total_with_vat
        assert doc["vat_total"] == out.vat_total
        assert [ln["total"] for ln in doc["lines"]] == [ln.line_total for ln in out.lines]
        assert [ln["vat"] for ln in doc["lines"]] == [ln.line_vat for ln in out.lines]
        assert [ln["sku"] for ln in doc["lines"]] == ["KL4867RAQFR", "SUP-1", "CRT-2"]
        for ln in doc["lines"]:  # the document is self-consistent: price x qty = sum
            assert (ln["price"] * ln["qty"]).quantize(D("0.01")) == ln["total"]
        assert doc["lines"][0]["vat_text"] == "Без НДС"
        assert "ООО «Ромашка»" in doc["text"]
        assert "Постоплата в течение 30 дней" in doc["text"]
        assert "до 27.12.2026" in doc["text"]
        assert "в течение 10 дней" in doc["text"]
        assert "Бондаренко Александр" in doc["text"]

    rows = (await db_session.execute(select(KpFile).order_by(KpFile.id))).scalars().all()
    assert len(rows) == 2 and all(r.size_bytes > 0 and len(r.sha256) == 64 for r in rows)


async def test_incomplete_quote_has_no_totals_and_is_not_rendered(db_session, settings):
    deal_id = await _seed(db_session)
    sku = (await db_session.execute(select(CatalogSku).where(CatalogSku.offer_id == "o2"))).scalar_one()
    sku.price = None
    with pytest.raises(QuoteError, match="SUP-1"):  # the automatic path never builds an unpriced КП
        await create_quote(db_session, deal_id, settings, today=TODAY)
    q = await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)  # a draft for review
    assert q.total_with_vat is None and "SUP-1" in (q.note or "")
    with pytest.raises(QuoteError):
        await issue_quote(db_session, q, settings, pdf=False)
    # the manager prices the line -> revision 2 is complete
    q2 = await edit_prices(db_session, deal_id, {1: D("10000.00")}, settings, base_revision=1, today=TODAY)
    assert q2.total_with_vat == D("196540.00")


async def test_edit_unknown_position_and_past_deadline_refused(db_session, settings):
    deal_id = await _seed(db_session, deadline=datetime.now(UTC) - timedelta(hours=1))
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    with pytest.raises(QuoteError):
        await edit_prices(db_session, deal_id, {9: D("1.00")}, settings, base_revision=1, today=TODAY)
    with pytest.raises(QuoteError, match="срок"):
        await issue_quote(db_session, q, settings, pdf=False)
    assert (await db_session.execute(select(Quote).where(Quote.deal_id == deal_id))).scalars().all() == [q]


async def test_revise_line_price_api_entry(db_session, settings, monkeypatch):
    import mprobot.config as config

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    from mprobot.kp.quote import revise_line_price

    deal_id = await _seed(db_session)
    q1 = await create_quote(db_session, deal_id, settings, today=TODAY)
    line = next(ln for ln in (await quote_out(db_session, q1)).lines if ln.position == 1)
    from mprobot.db.models import QuoteLine

    line_id = (await db_session.execute(
        select(QuoteLine.id).where(QuoteLine.quote_id == q1.id, QuoteLine.position == line.position))).scalar_one()
    new_id = await revise_line_price(db_session, q1.id, line_id, D("10000.00"), by="jury")
    q2 = await db_session.get(Quote, new_id)
    assert (q2.revision, q2.source, q2.created_by, q2.total_with_vat) == (2, "manager", "jury", D("196540.00"))
    await db_session.refresh(q1)
    assert q1.status == "superseded"
    with pytest.raises(QuoteConflict):  # the old revision is no longer editable
        await revise_line_price(db_session, q1.id, line_id, D("1.00"), by="jury")


FAKE_SOFFICE = """#!/bin/sh
out=""; last=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--outdir" ]; then out="$2"; shift; fi
  last="$1"; shift
done
name=$(basename "$last" .docx)
printf '%%PDF-1.4 fake %s' "$name" > "$out/$name.pdf"
"""


@pytest.fixture
def fake_soffice(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "soffice"
    exe.write_text(FAKE_SOFFICE)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return exe


def _published(settings) -> list:
    root = settings.data_dir / "kp"
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def test_auto_quote_needs_5_of_5_and_verified_matches(db_session, settings):
    deal_id = await _seed(db_session, met=4)
    with pytest.raises(QuoteError, match="5/5"):
        await create_quote(db_session, deal_id, settings, today=TODAY)
    draft = await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)
    assert draft.source == "manager" and draft.revision == 1
    deal = await db_session.get(Deal, deal_id)
    deal.met = 5
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    deal.met = 4  # the deal dropped below 5/5 before the files were made
    await db_session.flush()
    with pytest.raises(QuoteError, match="5/5"):
        await issue_quote(db_session, q, settings, pdf=False)


async def test_auto_quote_refuses_a_match_that_needs_check(db_session, settings):
    deal_id = await _seed(db_session, needs_check=True)
    with pytest.raises(QuoteError, match="SUP-1"):
        await create_quote(db_session, deal_id, settings, today=TODAY)
    assert (await create_quote(db_session, deal_id, settings, source="manager", today=TODAY)).revision == 1


async def test_price_edit_on_an_old_base_is_a_conflict(db_session, settings):
    deal_id = await _seed(db_session)
    await create_quote(db_session, deal_id, settings, today=TODAY)
    await edit_prices(db_session, deal_id, {1: D("10.00")}, settings, base_revision=1, today=TODAY)
    with pytest.raises(QuoteConflict):
        await edit_prices(db_session, deal_id, {2: D("20.00")}, settings, base_revision=1, today=TODAY)
    assert len((await db_session.execute(select(Quote).where(Quote.deal_id == deal_id))).scalars().all()) == 2


async def test_revision_writers_wait_for_the_deal_lock(engine, settings):
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        deal_id = await _seed(s, platform="lockplat")
        await s.commit()
    try:
        async with maker() as first, maker() as second:
            q1 = await create_quote(first, deal_id, settings, source="manager", today=TODAY)
            racing = asyncio.create_task(create_quote(second, deal_id, settings, source="manager", today=TODAY))
            await asyncio.sleep(0.3)
            assert not racing.done()  # waits for the first writer's deal lock
            await first.commit()
            q2 = await asyncio.wait_for(racing, 10)  # not a duplicate revision 1
            await second.commit()
            assert (q1.revision, q2.revision) == (1, 2)
    finally:
        async with maker() as s:
            await s.execute(delete(Platform).where(Platform.name == "lockplat"))
            await s.execute(delete(CatalogSku).where(CatalogSku.offer_id.in_(["o1", "o2", "o3"])))
            await s.commit()


async def test_stale_or_changed_lot_quote_is_not_issued(db_session, settings):
    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    q.status = "stale"
    await db_session.flush()
    with pytest.raises(QuoteError):
        await issue_quote(db_session, q, settings, pdf=False)
    q.status = "draft"
    lot = (await db_session.execute(select(Lot))).scalar_one()
    lot.content_hash = "h2"
    await db_session.flush()
    with pytest.raises(QuoteError, match="изменил"):
        await issue_quote(db_session, q, settings, pdf=False)
    assert (await db_session.execute(select(KpFile))).scalars().all() == []
    assert _published(settings) == []


async def test_revision_superseded_while_rendering_is_not_issued(db_session, settings, monkeypatch):
    deal_id = await _seed(db_session)
    q1 = await create_quote(db_session, deal_id, settings, today=TODAY)
    original = render.build_document

    async def build_then_edit(session, quote, **kw):
        doc = await original(session, quote, **kw)
        await edit_prices(session, deal_id, {1: D("10.00")}, settings, base_revision=1, today=TODAY)
        return doc

    monkeypatch.setattr(render, "build_document", build_then_edit)
    with pytest.raises(QuoteError, match="заменена"):
        await issue_quote(db_session, q1, settings, pdf=False)
    await db_session.refresh(q1)
    assert q1.status == "superseded"
    assert (await db_session.execute(select(KpFile))).scalars().all() == []
    assert _published(settings) == []


async def test_deadline_passing_during_render_blocks_issue(db_session, settings):
    start = datetime.now(UTC)
    deal_id = await _seed(db_session, deadline=start + timedelta(minutes=1))
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    ticks = iter([start, start + timedelta(minutes=2)])
    with pytest.raises(QuoteError, match="срок"):
        await issue_quote(db_session, q, settings, pdf=False, clock=lambda: next(ticks))
    await db_session.refresh(q)
    assert q.status == "draft"
    assert (await db_session.execute(select(KpFile))).scalars().all() == []
    assert _published(settings) == []


async def test_each_issue_attempt_publishes_immutable_files(db_session, settings, fake_soffice):
    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    first = {f.kind: (f.path, f.sha256) for f in await issue_quote(db_session, q, settings)}
    assert set(first) == {"docx", "pdf"}
    second = {f.kind: (f.path, f.sha256) for f in await issue_quote(db_session, q, settings)}
    for kind in ("docx", "pdf"):
        assert first[kind][0] != second[kind][0]
        assert "r1" in first[kind][0]
        for path, sha in (first[kind], second[kind]):  # every published file still matches its hash
            assert hashlib.sha256((settings.data_dir / path).read_bytes()).hexdigest() == sha
    rows = (await db_session.execute(select(KpFile).where(KpFile.quote_id == q.id))).scalars().all()
    assert {(r.kind, r.path, r.sha256) for r in rows} == {(k, *v) for k, v in second.items()}
    assert not [p for p in (settings.data_dir / "kp").rglob("*") if ".staging" in p.name]


@pytest.mark.skipif(soffice_binary() is None, reason="LibreOffice not installed (runs in the worker image)")
async def test_pdf_of_both_mixed_vat_revisions_matches_the_persisted_amounts(db_session, settings):
    deal_id = await _seed(db_session)
    q1 = await create_quote(db_session, deal_id, settings, today=TODAY)
    files1 = await issue_quote(db_session, q1, settings)
    out1 = await quote_out(db_session, q1)
    q2 = await edit_prices(db_session, deal_id, {1: D("10000.00")}, settings, base_revision=1, today=TODAY)
    files2 = await issue_quote(db_session, q2, settings)
    out2 = await quote_out(db_session, q2)
    assert out1.total_with_vat != out2.total_with_vat
    for files, out in ((files1, out1), (files2, out2)):
        pdf = settings.data_dir / next(f.path for f in files if f.kind == "pdf")
        text = re.sub(r"\s", "", " ".join(page.extract_text() for page in PdfReader(pdf).pages))
        expected = [out.total_with_vat, out.vat_total]
        expected += [ln.line_total for ln in out.lines]
        expected += [ln.line_vat for ln in out.lines if ln.vat_mode != "exempt"]
        for amount in expected:
            assert re.sub(r"\s", "", fmt_money(amount)) in text, amount
        assert "БезНДС" in text
        other = out2 if out is out1 else out1
        assert re.sub(r"\s", "", fmt_money(other.total_with_vat)) not in text


# --- recheck round: K1 issue gate, one lock order, clock after the final queries -------------------


async def _refused_and_untouched(session, settings, q, match):
    with pytest.raises(QuoteError, match=match):
        await issue_quote(session, q, settings, pdf=False)
    await session.refresh(q)
    assert q.status == "draft"
    assert q.note and "не выпущено" in q.note  # the reason stays on the draft
    assert (await session.execute(select(KpFile))).scalars().all() == []
    assert _published(settings) == []


async def _item_match(session, position):
    item = (await session.execute(select(LotItem).where(LotItem.position == position))).scalar_one()
    return (await session.execute(select(Match).where(Match.lot_item_id == item.id))).scalar_one_or_none()


async def test_auto_issue_refused_when_a_match_was_removed(db_session, settings):
    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    await db_session.delete(await _item_match(db_session, 1))
    await db_session.flush()
    await _refused_and_untouched(db_session, settings, q, "SUP-1")


async def test_auto_issue_refused_when_a_match_changed_offer(db_session, settings):
    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    (await _item_match(db_session, 1)).offer_id = "o3"
    await db_session.flush()
    await _refused_and_untouched(db_session, settings, q, "SUP-1")


async def test_auto_issue_refused_when_a_match_now_needs_check(db_session, settings):
    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    (await _item_match(db_session, 1)).needs_check = True
    await db_session.flush()
    await _refused_and_untouched(db_session, settings, q, "SUP-1")
    # a manager revision of the same lines is the reviewed path and still issues
    q2 = await edit_prices(db_session, deal_id, {}, settings, base_revision=1, today=TODAY)
    assert {f.kind for f in await issue_quote(db_session, q2, settings, pdf=False)} == {"docx"}


async def test_auto_issue_refused_when_a_line_snapshot_is_incomplete(db_session, settings):
    from mprobot.db.models import QuoteLine

    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    line = (await db_session.execute(
        select(QuoteLine).where(QuoteLine.quote_id == q.id, QuoteLine.position == 2))).scalar_one()
    line.vat = None
    await db_session.flush()
    await _refused_and_untouched(db_session, settings, q, "CRT-2")


class _Statements:
    """Every SQL statement the engine runs, for lock-order and timing assertions."""

    def __init__(self, engine):
        from sqlalchemy import event

        self.sql: list[str] = []
        self._engine = engine.sync_engine
        self._event = event
        event.listen(self._engine, "before_cursor_execute", self._on)

    def _on(self, conn, cursor, statement, params, context, many):
        self.sql.append(" ".join(statement.split()))

    def close(self):
        self._event.remove(self._engine, "before_cursor_execute", self._on)

    def first_locks(self, since: int = 0) -> list[str]:
        """Tables in the order their rows are first locked (SELECT ... FOR [NO KEY] UPDATE, UPDATE, DELETE)."""
        seen: list[str] = []
        for s in self.sql[since:]:
            m = (re.match(r"SELECT .* FROM (\w+) .*FOR (NO KEY )?UPDATE", s)
                 or re.match(r"UPDATE (\w+) ", s) or re.match(r"DELETE FROM (\w+) ", s))
            if m and m.group(1) in ("lots", "deals", "quotes") and m.group(1) not in seen:
                seen.append(m.group(1))
        return seen


@pytest.fixture
def statements(engine):
    rec = _Statements(engine)
    yield rec
    rec.close()


async def test_revision_writers_and_issue_lock_lot_then_deal_then_quote(db_session, settings, statements):
    deal_id = await _seed(db_session)
    start = len(statements.sql)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    assert statements.first_locks(start) == ["lots", "deals", "quotes"]
    start = len(statements.sql)
    await edit_prices(db_session, deal_id, {1: D("10.00")}, settings, base_revision=1, today=TODAY)
    assert statements.first_locks(start) == ["lots", "deals", "quotes"]
    await db_session.refresh(q)
    q = (await db_session.execute(select(Quote).where(Quote.revision == 2))).scalar_one()
    start = len(statements.sql)
    await issue_quote(db_session, q, settings, pdf=False)
    assert statements.first_locks(start) == ["lots", "deals", "quotes"]


async def test_collector_stale_marking_locks_lot_then_deal_then_quote(db_session, settings, statements):
    from mprobot.core.runner import mark_kp_stale

    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    lot = (await db_session.execute(select(Lot))).scalar_one()
    start = len(statements.sql)
    await mark_kp_stale(db_session, lot.id)
    assert statements.first_locks(start) == ["lots", "deals", "quotes"]
    await db_session.refresh(q)
    deal = await db_session.get(Deal, deal_id)
    await db_session.refresh(deal)
    assert (q.status, deal.kp_status) == ("stale", "stale")


async def test_issue_samples_the_clock_after_every_final_query(db_session, settings, statements):
    deal_id = await _seed(db_session)
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    marks: list[int] = []

    def clock():
        marks.append(len(statements.sql))
        return datetime.now(UTC)

    await issue_quote(db_session, q, settings, pdf=False, clock=clock)
    after_last_clock = statements.sql[marks[-1]:]
    assert after_last_clock, "publication writes follow the final clock reading"
    assert not [s for s in after_last_clock if s.startswith("SELECT")], after_last_clock
