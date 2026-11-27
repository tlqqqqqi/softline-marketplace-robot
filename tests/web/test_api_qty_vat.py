"""Manager quantity and VAT edits through the API with the real reviser: a line derived from the lot title
(qty 0, VAT unknown, price on request) becomes a complete quote, and the pending builder renders its КП."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select

import mprobot.kp.render as render
from mprobot.config import Settings
from mprobot.db.models import CatalogSku, Deal, KpFile, Lot, Platform, Quote, QuoteLine
from mprobot.kp import stage as kp_stage
from mprobot.kp.pdf import PdfUnavailable

D = Decimal


@pytest.fixture(autouse=True)
def _no_soffice(monkeypatch):
    def no_pdf(*_a, **_k):
        raise PdfUnavailable("soffice not found")
    monkeypatch.setattr(render, "convert_to_pdf", no_pdf)


@pytest.fixture
def settings(database_url, tmp_path, monkeypatch):
    s = Settings(database_url=database_url, data_dir=tmp_path, web_login="jury", web_password="s3cret",
                 web_session_secret="k" * 32, fit_threshold=0, public_base_url="https://robot.example",
                 _env_file=None)
    monkeypatch.setattr("mprobot.config.get_settings", lambda: s)
    return s


async def _seed_title_line(session_factory) -> tuple[int, int]:
    """Like live deal 70: one draft line from the lot title, on-request offer, qty 0, VAT unknown."""
    async with session_factory() as s, s.begin():
        s.add(Platform(name="pk", title="Площадка", transport="direct"))
        await s.flush()
        lot = Lot(platform="pk", external_id="PK-70", url="https://pk.example/70", title="Гранд-Смета",
                  customer_name="ООО «Заказчик»", content_hash="h70", stage="kp_ready",
                  kp_deadline=datetime.now(UTC) + timedelta(days=3))
        s.add(lot)
        s.add(CatalogSku(offer_id="pk-grand-smeta", sku="ON-REQUEST-pk-grand-smeta",
                         sku_norm="on-request-pk-grand-smeta", name="ГРАНД-Смета", price=None, vat=None,
                         price_includes_vat=None))
        await s.flush()
        deal = Deal(lot_id=lot.id, met=3)
        s.add(deal)
        await s.flush()
        quote = Quote(deal_id=deal.id, revision=1, status="draft", source="manager", lot_hash="h70",
                      note="ON-REQUEST-pk-grand-smeta: количество не указано")
        s.add(quote)
        await s.flush()
        line = QuoteLine(quote_id=quote.id, position=0, offer_id="pk-grand-smeta", sku="ON-REQUEST-pk-grand-smeta",
                         name="ГРАНД-Смета", qty=D("0"), unit="шт", vat=None, vat_mode="unknown",
                         unit_price=D("0"), line_ex_vat=D("0"), line_vat=D("0"), line_total=D("0"))
        s.add(line)
        await s.flush()
        return deal.id, line.id


@pytest.fixture
async def client(session_factory, settings):
    from mprobot.web.app import create_app

    app = create_app(settings=settings, session_factory=session_factory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/login", json={"login": "jury", "password": "s3cret"})).status_code == 200
        yield c


async def _count(session_factory, deal_id):
    async with session_factory() as s:
        return await s.scalar(select(func.count()).select_from(Quote).where(Quote.deal_id == deal_id))


async def test_line_edit_with_qty_vat_and_price_completes_the_quote_and_the_kp_is_rendered(
        client, session_factory, settings):
    deal_id, line_id = await _seed_title_line(session_factory)
    r = await client.patch(f"/api/deals/{deal_id}/lines/{line_id}",
                           json={"base_revision": 1, "qty": "3", "vat_rate": "0.22", "unit_price": "1000"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["revision"], body["source"]) == (2, "manager")
    assert (body["total_ex_vat"], body["vat_total"], body["total_with_vat"]) == ("3000.00", "660.00", "3660.00")
    [ln] = body["lines"]
    assert (ln["qty"], ln["vat"], ln["override_price"]) == ("3.000", "0.2200", "1000.00")
    async with session_factory() as s:
        assert (await s.get(Deal, deal_id)).kp_status == "pending"

    assert await kp_stage.build_pending(session_factory, settings) == {deal_id: "ready"}
    async with session_factory() as s:
        quote = await s.scalar(select(Quote).where(Quote.deal_id == deal_id, Quote.revision == 2))
        kinds = (await s.execute(select(KpFile.kind).where(KpFile.quote_id == quote.id))).scalars().all()
    assert quote.status == "issued" and kinds == ["docx"]


async def test_prices_edit_sets_exempt_vat_and_later_price_edits_keep_the_manager_qty_and_vat(
        client, session_factory):
    deal_id, _line_id = await _seed_title_line(session_factory)
    r = await client.patch(f"/api/deals/{deal_id}/prices", json={
        "base_revision": 1, "lines": [{"position": 0, "qty": "2", "vat_rate": "exempt", "unit_price": "500"}]})
    assert r.status_code == 200, r.text
    assert (r.json()["total_with_vat"], r.json()["lines"][0]["vat_mode"]) == ("1000.00", "exempt")

    r = await client.patch(f"/api/deals/{deal_id}/prices",
                           json={"base_revision": 2, "lines": [{"position": 0, "unit_price": "600"}]})
    assert r.status_code == 200, r.text
    [ln] = r.json()["lines"]
    assert (ln["qty"], ln["vat"], ln["vat_mode"]) == ("2.000", "0.0000", "exempt")
    assert r.json()["total_with_vat"] == "1200.00"


async def test_qty_only_edit_keeps_the_quote_incomplete_with_the_next_reason(client, session_factory):
    deal_id, line_id = await _seed_title_line(session_factory)
    r = await client.patch(f"/api/deals/{deal_id}/lines/{line_id}", json={"base_revision": 1, "qty": "5"})
    assert r.status_code == 200, r.text
    assert r.json()["total_with_vat"] is None and r.json()["lines"][0]["qty"] == "5.000"
    async with session_factory() as s:
        quote = await s.scalar(select(Quote).where(Quote.deal_id == deal_id, Quote.revision == 2))
    assert "НДС не определён" in quote.note


async def test_a_stale_base_revision_is_409_for_qty_edits(client, session_factory):
    deal_id, line_id = await _seed_title_line(session_factory)
    assert (await client.patch(f"/api/deals/{deal_id}/lines/{line_id}",
                               json={"base_revision": 1, "qty": "1"})).status_code == 200
    r = await client.patch(f"/api/deals/{deal_id}/prices",
                           json={"base_revision": 1, "lines": [{"position": 0, "vat_rate": "0.22"}]})
    assert r.status_code == 409
    assert await _count(session_factory, deal_id) == 2


@pytest.mark.parametrize("edit", [
    {"qty": "0"}, {"qty": "-1"}, {"vat_rate": "0.1"}, {"vat_rate": "bogus"}, {}, {"unit_price": "-1"},
])
async def test_invalid_edits_are_422_and_write_nothing(client, session_factory, edit):
    deal_id, line_id = await _seed_title_line(session_factory)
    r = await client.patch(f"/api/deals/{deal_id}/lines/{line_id}", json={"base_revision": 1, **edit})
    assert r.status_code == 422, r.text
    r = await client.patch(f"/api/deals/{deal_id}/prices",
                           json={"base_revision": 1, "lines": [{"position": 0, **edit}]})
    assert r.status_code == 422, r.text
    assert await _count(session_factory, deal_id) == 1


async def test_an_edit_whose_amounts_overflow_the_money_column_is_422(client, session_factory):
    deal_id, line_id = await _seed_title_line(session_factory)
    r = await client.patch(f"/api/deals/{deal_id}/lines/{line_id}", json={
        "base_revision": 1, "qty": "2", "vat_rate": "0.22", "unit_price": "999999999999.99"})
    assert r.status_code == 422, r.text
    assert await _count(session_factory, deal_id) == 1
