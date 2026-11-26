"""Quote revisions on a real DB: mixed-VAT quote, price edit -> revision 2, both DOCX match API totals."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from kp_docx_reader import read_kp
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.db.models import Analysis, CatalogSku, Deal, KpFile, Lot, LotItem, Match, Platform, Quote
from mprobot.kp.quote import QuoteError, create_quote, edit_prices, quote_out
from mprobot.kp.render import issue_quote

D = Decimal
TODAY = date(2026, 11, 27)


async def _seed(session, *, deadline=None) -> int:
    session.add(Platform(name="etpgpb", title="ЭТП ГПБ", transport="direct"))
    await session.flush()
    lot = Lot(platform="etpgpb", external_id="ZK-15", url="https://x/15", title="Лицензии",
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
                          needs_check=False))
    session.add_all([
        Analysis(lot_id=lot.id, task="classify", prompt_version="v1", lot_hash="h1",
                 result={"payment_type": "postpay", "payment_days": 30, "kp_validity_min_days": 30}),
        Analysis(lot_id=lot.id, task="read_docs", prompt_version="v1", lot_hash="h1",
                 result={"delivery_days": 10, "payment_days": None}),
    ])
    deal = Deal(lot_id=lot.id, met=5)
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

    q2 = await edit_prices(db_session, deal_id, {1: D("10000.00")}, settings, created_by="jury", today=TODAY)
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
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    assert q.total_with_vat is None and "SUP-1" in (q.note or "")
    with pytest.raises(QuoteError):
        await issue_quote(db_session, q, settings, pdf=False)
    # the manager prices the line -> revision 2 is complete
    q2 = await edit_prices(db_session, deal_id, {1: D("10000.00")}, settings, today=TODAY)
    assert q2.total_with_vat == D("196540.00")


async def test_edit_unknown_position_and_past_deadline_refused(db_session, settings):
    deal_id = await _seed(db_session, deadline=datetime.now(UTC) - timedelta(hours=1))
    q = await create_quote(db_session, deal_id, settings, today=TODAY)
    with pytest.raises(QuoteError):
        await edit_prices(db_session, deal_id, {9: D("1.00")}, settings, today=TODAY)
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
    with pytest.raises(QuoteError):  # the old revision is no longer editable
        await revise_line_price(db_session, q1.id, line_id, D("1.00"), by="jury")
