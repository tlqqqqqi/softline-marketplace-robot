"""GET /api/deals/{id}: the КП checklist (`kp_missing`, `kp_ready`) and the progress of a requested build."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from mprobot.config import Settings
from mprobot.db.models import Deal
from mprobot.kp.progress import Reporter
from mprobot.web.app import create_app
from tests.web.seed import seed


@pytest.fixture
async def client(session_factory, tmp_path, database_url):
    seeded = await seed(session_factory, tmp_path)
    settings = Settings(database_url=database_url, data_dir=tmp_path, web_login="jury", web_password="s3cret",
                        web_session_secret="k" * 32, fit_threshold=0, public_base_url="https://robot.example")
    app = create_app(settings=settings, session_factory=session_factory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/login", json={"login": "jury", "password": "s3cret"})).status_code == 200
        yield c, seeded


async def test_a_deal_with_everything_known_is_ready(client):
    c, sd = client
    d = (await c.get(f"/api/deals/{sd.top_deal}")).json()
    assert (d["kp_ready"], d["kp_missing"]) == (True, [])
    assert d["kp_progress"] is None  # nothing was requested


async def test_a_deal_without_an_offer_lists_what_is_missing(client):
    c, sd = client
    d = (await c.get(f"/api/deals/{sd.mid_deal}")).json()
    assert d["kp_ready"] is False
    assert d["kp_missing"] == [
        {"position": 0, "field": "vat_mode", "label": "Позиция 1: укажите НДС (22% / без НДС)", "editable": False},
        {"position": 0, "field": "offer", "label": "Позиция 1: товар каталога не подобран - укажите цену",
         "editable": False},
    ]


async def test_a_requested_build_shows_queued_then_its_step(client, session_factory):
    c, sd = client
    assert (await c.post(f"/api/deals/{sd.mid_deal}/kp")).status_code == 202
    d = (await c.get(f"/api/deals/{sd.mid_deal}")).json()
    assert d["kp_progress"] == {"state": "queued", "pct": 5, "step": "в очереди"}

    async with session_factory() as s:
        request = (await s.get(Deal, sd.mid_deal)).updated_at
    reporter = Reporter(session_factory, sd.mid_deal)
    reporter.start(request)
    await reporter.step("docx")
    d = (await c.get(f"/api/deals/{sd.mid_deal}")).json()
    assert d["kp_progress"] == {"state": "building", "pct": 75, "step": "формирование DOCX"}

    stale = Reporter(session_factory, sd.mid_deal)  # a row left by an earlier request
    stale.start(datetime(2020, 1, 1, tzinfo=UTC))
    await stale.step("pdf")
    d = (await c.get(f"/api/deals/{sd.mid_deal}")).json()
    assert d["kp_progress"]["state"] == "queued"


async def test_a_tier_line_asks_for_a_price_confirmation(client, session_factory):
    from sqlalchemy import update

    from mprobot.db.models import Match

    c, sd = client
    async with session_factory() as s, s.begin():
        await s.execute(update(Match).where(Match.offer_id == "140181").values(
            shortlist=[{"offer_id": "140181", "sku": "KL4867RAQFR", "tier_out_of_band": True}]))
    d = (await c.get(f"/api/deals/{sd.top_deal}")).json()
    assert d["kp_ready"] is False and d["kp_notes"] == []
    assert [m for m in d["kp_missing"] if m["position"] == 0] == [
        {"position": 0, "field": "unit_price", "editable": True,
         "label": "Позиция 1: тир по количеству вне прайса - подтвердите цену"}]
    assert d["items"][0]["match"]["price_tier_out_of_band"] is True
    assert d["items"][1]["match"]["price_tier_out_of_band"] is False
