"""API <-> КП module contract with the real reviser (mprobot.kp.quote): base revision, 409 on conflict,
422 on a refused edit, excluded lots hidden from the deal list."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select

from mprobot.config import Settings
from mprobot.db.models import Deal, Quote
from mprobot.kp.quote import QuoteConflict, QuoteError
from mprobot.web.app import create_app
from tests.web.seed import seed


def _settings(database_url, tmp_path):
    return Settings(database_url=database_url, data_dir=tmp_path, web_login="jury", web_password="s3cret",
                    web_session_secret="k" * 32, fit_threshold=0, public_base_url="https://robot.example")


@pytest.fixture
async def make_client(session_factory, tmp_path, database_url):
    seeded = await seed(session_factory, tmp_path)
    clients = []

    async def make(reviser=None):
        app = create_app(settings=_settings(database_url, tmp_path), session_factory=session_factory,
                         quote_reviser=reviser)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        clients.append(client)
        assert (await client.post("/api/login", json={"login": "jury", "password": "s3cret"})).status_code == 200
        return client

    yield make, seeded
    for c in clients:
        await c.aclose()


async def _revisions(session_factory, deal_id):
    async with session_factory() as s:
        return (await s.execute(select(func.count()).select_from(Quote).where(Quote.deal_id == deal_id))).scalar_one()


async def test_price_edit_on_the_latest_base_revision_makes_a_pending_manager_revision(make_client, session_factory):
    make, sd = make_client
    client = await make()
    r = await client.patch(f"/api/deals/{sd.top_deal}/prices",
                           json={"base_revision": 1, "lines": [{"position": 0, "unit_price": "3000"}]})
    assert r.status_code == 200, r.text
    assert (r.json()["revision"], r.json()["source"], r.json()["total_ex_vat"]) == (2, "manager", "150000.00")
    async with session_factory() as s:
        assert (await s.get(Deal, sd.top_deal)).kp_status == "pending"  # the worker job issues it


async def test_price_edit_on_an_old_base_revision_is_409_and_writes_nothing(make_client, session_factory):
    make, sd = make_client
    client = await make()
    ok = await client.patch(f"/api/deals/{sd.top_deal}/prices",
                            json={"base_revision": 1, "lines": [{"position": 0, "unit_price": "3000"}]})
    assert ok.status_code == 200
    stale = await client.patch(f"/api/deals/{sd.top_deal}/prices",
                               json={"base_revision": 1, "lines": [{"position": 0, "unit_price": "2900"}]})
    assert stale.status_code == 409 and "ревизия 2" in stale.json()["detail"]
    assert await _revisions(session_factory, sd.top_deal) == 2


async def test_line_edit_on_an_old_base_revision_is_409(make_client, session_factory):
    make, sd = make_client
    client = await make()
    line = sd.line_ids[0]
    assert (await client.patch(f"/api/deals/{sd.top_deal}/lines/{line}",
                               json={"base_revision": 1, "unit_price": "3000"})).status_code == 200
    r = await client.patch(f"/api/deals/{sd.top_deal}/lines/{line}", json={"base_revision": 1, "unit_price": "1"})
    assert r.status_code == 409
    assert await _revisions(session_factory, sd.top_deal) == 2


async def test_an_unknown_base_revision_is_404(make_client):
    make, sd = make_client
    client = await make()
    r = await client.patch(f"/api/deals/{sd.top_deal}/prices",
                           json={"base_revision": 7, "lines": [{"position": 0, "unit_price": "3000"}]})
    assert r.status_code == 404


@pytest.mark.parametrize(("exc", "status"), [(QuoteConflict("уже изменено"), 409), (QuoteError("нельзя"), 422)])
async def test_reviser_errors_map_to_http(make_client, session_factory, exc, status):
    async def reviser(*_a, **_k):
        raise exc

    make, sd = make_client
    client = await make(reviser)
    r = await client.patch(f"/api/deals/{sd.top_deal}/prices", json={"lines": [{"position": 0, "unit_price": "1"}]})
    assert r.status_code == status and r.json()["detail"] == str(exc)
    r = await client.patch(f"/api/deals/{sd.top_deal}/lines/{sd.line_ids[0]}", json={"unit_price": "1"})
    assert r.status_code == status


async def test_deals_of_excluded_lots_are_not_listed(make_client, session_factory):
    make, sd = make_client
    async with session_factory() as s, s.begin():
        s.add(Deal(lot_id=sd.excluded_lot, met=None, reason="исключено: H1: не ПО"))
    client = await make()
    body = (await client.get("/api/deals?min_fit=0")).json()
    listed = {item["deal_id"] if "deal_id" in item else item["id"] for item in body["items"]}
    async with session_factory() as s:
        excluded_deal = (await s.execute(select(Deal.id).where(Deal.lot_id == sd.excluded_lot))).scalar_one()
    assert excluded_deal not in listed and sd.top_deal in listed


def test_the_refusal_reason_of_the_last_kp_build_is_shown():
    from mprobot.web.views import _refusal

    assert _refusal("ручная цена; не выпущено: КП не готово: Позиция 1: НДС не определён") == \
        "Позиция 1: НДС не определён"
    assert _refusal("ручная цена") is None and _refusal(None) is None
