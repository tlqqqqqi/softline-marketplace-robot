"""The showcase («Идеальные заявки»): /api/public/... needs the same login as the rest of /api (401 without it),
and serves only lots marked raw.reference = true; anything else is 404."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import update

from mprobot.config import Settings
from mprobot.db.models import Deal, KpFile, Lot, Quote
from mprobot.web.app import create_app
from mprobot.web.schemas import DealDetail
from tests.web.seed import seed


async def _mark(sf, lot_id: int, **raw) -> None:
    async with sf() as s, s.begin():
        lot = await s.get(Lot, lot_id)
        lot.raw = {**(lot.raw or {}), **raw}


@pytest.fixture
async def pub(session_factory, tmp_path, database_url):
    settings = Settings(database_url=database_url, data_dir=tmp_path, web_login="jury", web_password="s3cret",
                        web_session_secret="k" * 32, fit_threshold=4)
    seeded = await seed(session_factory, tmp_path)
    app = create_app(settings=settings, session_factory=session_factory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as anon:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            r = await client.post("/api/login", json={"login": "jury", "password": "s3cret"})
            assert r.status_code == 200, r.text
            yield client, anon, seeded, session_factory


async def test_every_showcase_endpoint_needs_a_login(pub):
    client, anon, sd, sf = pub
    await _mark(sf, sd.top_lot, reference=True, retro=True)
    for path in ("/api/public/deals", f"/api/public/deals/{sd.top_deal}", f"/api/public/files/{sd.pdf_file}",
                 "/api/public/deals/999999", "/api/public/files/999999"):
        assert (await anon.get(path)).status_code == 401, path
    for path in ("/api/public/deals", f"/api/public/deals/{sd.top_deal}", f"/api/public/files/{sd.pdf_file}"):
        assert (await client.get(path)).status_code == 200, path


async def test_reference_deal_list_detail_and_files_for_a_signed_in_user(pub):
    anon, _, sd, sf = pub
    await _mark(sf, sd.top_lot, reference=True, retro=True)

    r = await anon.get("/api/public/deals")
    assert r.status_code == 200, r.text
    body = r.json()
    assert [d["id"] for d in body["items"]] == [sd.top_deal] and body["total"] == 1
    item = body["items"][0]
    assert item["met"] == 5 and item["retro"] is True and item["kp_status"] == "ready"
    assert item["platform_title"] == "Тестовая площадка" and item["customer_name"] == "ООО «Пример»"
    assert [(c["code"], c["state"], c["why"]) for c in item["criteria"]] == [
        (f"C{n}", "pass", "ok") for n in range(1, 6)]
    assert item["margin"] is None  # the store's cost and margin are internal

    r = await anon.get(f"/api/public/deals/{sd.top_deal}")
    assert r.status_code == 200, r.text
    d = DealDetail.model_validate(r.json())
    assert d.met == 5 and [c.code for c in d.criteria] == ["C1", "C2", "C3", "C4", "C5"]
    assert d.evidence["nmc"].quote == "НМЦ: 184500.00" and d.payment_text == "Оплата 7 р.д."
    assert d.items[0].match.sku == "KL4867RAQFR"
    assert d.quote.total_with_vat is not None and d.quote.lines[0].unit_price is not None
    assert d.margin_detail.cost_ex_vat is None and d.margin_detail.margin is None and d.margin is None
    urls = {f.kind: f.url for f in d.quote.files}
    assert urls == {"docx": f"/api/public/files/{sd.docx_file}", "pdf": f"/api/public/files/{sd.pdf_file}"}

    r = await anon.get(urls["pdf"])
    assert r.status_code == 200 and r.content == b"%PDF-1.4 fake"
    assert r.headers["content-type"] == "application/pdf"


async def test_non_reference_and_excluded_lots_are_404(pub):
    anon, _, sd, sf = pub
    # nothing marked: the showcase is empty and nothing leaks
    assert (await anon.get("/api/public/deals")).json() == {"items": [], "total": 0, "min_fit": 0}
    assert (await anon.get(f"/api/public/deals/{sd.top_deal}")).status_code == 404
    assert (await anon.get(f"/api/public/deals/{sd.mid_deal}")).status_code == 404
    assert (await anon.get(f"/api/public/files/{sd.pdf_file}")).status_code == 404
    assert (await anon.get("/api/public/deals/999999")).status_code == 404
    assert (await anon.get("/api/public/files/999999")).status_code == 404

    # marked, but excluded since: out of the showcase, files too
    await _mark(sf, sd.top_lot, reference=True)
    async with sf() as s, s.begin():
        await s.execute(update(Lot).where(Lot.id == sd.top_lot).values(stage="excluded", excluded_reason="H2: дорого"))
    assert (await anon.get("/api/public/deals")).json()["items"] == []
    assert (await anon.get(f"/api/public/deals/{sd.top_deal}")).status_code == 404
    assert (await anon.get(f"/api/public/files/{sd.pdf_file}")).status_code == 404

    # reference = "true" (a string) or 1 is not an explicit mark
    async with sf() as s, s.begin():
        await s.execute(update(Lot).where(Lot.id == sd.top_lot).values(stage="kp_ready", excluded_reason=None))
    await _mark(sf, sd.top_lot, reference="true")
    assert (await anon.get(f"/api/public/deals/{sd.top_deal}")).status_code == 404


async def test_a_reference_deal_serves_only_its_current_kp_files(pub):
    anon, _, sd, sf = pub
    await _mark(sf, sd.top_lot, reference=True)
    # a file of the other (non-reference) deal's quote is not reachable through the public route
    async with sf() as s, s.begin():
        q = Quote(deal_id=sd.mid_deal, revision=1, status="issued", source="auto", lot_hash="x" * 64)
        s.add(q)
        await s.flush()
        f = KpFile(quote_id=q.id, kind="pdf", path="kp/1.pdf", sha256="2" * 64, size_bytes=13)
        s.add(f)
        await s.flush()
        other_file = f.id
        # a superseded revision of the reference deal is not served either
        old = Quote(deal_id=sd.top_deal, revision=2, status="superseded", source="auto", lot_hash="y" * 64)
        s.add(old)
        await s.flush()
        stale = KpFile(quote_id=old.id, kind="pdf", path="kp/1.pdf", sha256="3" * 64, size_bytes=13)
        s.add(stale)
        await s.flush()
        stale_file = stale.id
    assert (await anon.get(f"/api/public/files/{other_file}")).status_code == 404
    assert (await anon.get(f"/api/public/files/{stale_file}")).status_code == 404
    assert (await anon.get(f"/api/public/files/{sd.pdf_file}")).status_code == 200


async def test_private_api_stays_closed_and_public_has_no_mutations(pub):
    client, anon, sd, sf = pub
    await _mark(sf, sd.top_lot, reference=True)
    for path in ("/api/deals", f"/api/deals/{sd.top_deal}", "/api/excluded", "/api/stats", "/api/platforms",
                 "/api/settings", "/api/export.xlsx", f"/api/files/{sd.pdf_file}", "/api/me"):
        assert (await anon.get(path)).status_code == 401, path
    assert (await anon.post(f"/api/deals/{sd.top_deal}/kp")).status_code == 401
    assert (await anon.post(f"/api/deals/{sd.top_deal}/read-docs")).status_code == 401
    assert (await anon.patch(f"/api/deals/{sd.top_deal}/prices", json={"lines": []})).status_code == 401
    assert (await anon.put("/api/settings", json={})).status_code == 401
    # the public prefix answers reads only
    for method, path in (("POST", f"/api/public/deals/{sd.top_deal}/kp"),
                         ("PATCH", f"/api/public/deals/{sd.top_deal}/prices"),
                         ("POST", f"/api/public/deals/{sd.top_deal}/read-docs"),
                         ("DELETE", f"/api/public/deals/{sd.top_deal}"),
                         ("POST", "/api/public/deals")):
        assert (await client.request(method, path)).status_code in (404, 405), (method, path)
    for path in ("/api/public/stats", "/api/public/platforms", "/api/public/settings", "/api/public/excluded"):
        assert (await client.get(path)).status_code == 404, path
    async with sf() as s:
        assert (await s.get(Deal, sd.top_deal)).kp_status == "ready"


async def test_spa_serves_the_start_page_showcase_and_old_deal_links(tmp_path, database_url):
    spa = tmp_path / "dist"
    (spa / "assets").mkdir(parents=True)
    (spa / "index.html").write_text("<!doctype html><div id=root></div>")
    app = create_app(settings=Settings(database_url=database_url, data_dir=tmp_path), session_factory=None,
                     spa_dir=spa)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as anon:
        for path in ("/", "/ideal", "/ideal/5", "/deals", "/deals/5", "/login"):
            r = await anon.get(path)
            assert r.status_code == 200 and "id=root" in r.text, path
        assert (await anon.get("/api/public/nothing")).status_code == 404
