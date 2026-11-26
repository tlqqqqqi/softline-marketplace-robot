"""Review round for the web API: export injection, atomic price edits, login writes, cookie hardening,
ex-VAT pipeline value, vendor discount bounds."""

from __future__ import annotations

import io
import logging
from decimal import Decimal

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select, update

from mprobot.config import Settings
from mprobot.db.models import Deal, Lot, Quote, User
from mprobot.web import auth
from mprobot.web.app import create_app
from mprobot.web.schemas import Stats
from tests.web.seed import seed
from tests.web.test_api import fake_reviser


def _settings(database_url, tmp_path, **kw):
    base = dict(database_url=database_url, data_dir=tmp_path, web_login="jury", web_password="s3cret",
                web_session_secret="k" * 32, fit_threshold=4, public_base_url="https://robot.example")
    return Settings(**{**base, **kw})


@pytest.fixture
async def env(session_factory, tmp_path, database_url):
    seeded = await seed(session_factory, tmp_path)
    app = create_app(settings=_settings(database_url, tmp_path), session_factory=session_factory,
                     quote_reviser=fake_reviser)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield app, client, seeded, session_factory


async def _login(client, login="jury", password="s3cret"):
    return await client.post("/api/login", json={"login": login, "password": password})


# F1 ------------------------------------------------------------------------------------------------

async def test_export_stores_formula_like_text_as_text(env):
    app, client, sd, sf = env
    payload = '=HYPERLINK("http://x","y")'
    async with sf() as s:
        await s.execute(update(Lot).where(Lot.id == sd.top_lot).values(
            title=payload, customer_name="+cmd|calc", url="javascript:alert(1)"))
        await s.execute(update(Deal).where(Deal.id == sd.top_deal).values(reason="@SUM(A1)"))
        await s.commit()
    assert (await _login(client)).status_code == 200
    r = await client.get("/api/export.xlsx")
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(r.content))["Топ"]
    header = [c.value for c in ws[1]]
    title = ws.cell(2, header.index("Наименование") + 1)
    assert title.data_type == "s" and title.value == payload
    assert ws.cell(2, header.index("Заказчик") + 1).data_type == "s"
    assert ws.cell(2, header.index("Причина") + 1).value == "@SUM(A1)"
    assert ws.cell(2, header.index("Ссылка") + 1).hyperlink is None  # javascript: is not linked
    assert ws.cell(2, header.index("КП") + 1).hyperlink.target.startswith("https://robot.example/")


# F3 ------------------------------------------------------------------------------------------------

async def test_price_batch_with_one_bad_position_changes_nothing(env):
    app, client, sd, sf = env
    await _login(client)
    r = await client.patch(f"/api/deals/{sd.top_deal}/prices",
                           json={"lines": [{"position": 0, "unit_price": "3100"}, {"position": 99, "unit_price": "1"}]})
    assert r.status_code == 404
    async with sf() as s:
        assert await s.scalar(select(func.count(Quote.id)).where(Quote.deal_id == sd.top_deal)) == 1
        assert (await s.get(Deal, sd.top_deal)).kp_status == "ready"
    empty = await client.patch(f"/api/deals/{sd.top_deal}/prices", json={"lines": []})
    assert empty.status_code == 422


async def test_price_batch_applies_all_lines_in_one_commit(env):
    app, client, sd, sf = env
    await _login(client)
    lines = [{"position": 0, "unit_price": "3100"}, {"position": 0, "unit_price": "3000"}]
    r = await client.patch(f"/api/deals/{sd.top_deal}/prices", json={"lines": lines})
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 3 and r.json()["total_ex_vat"] == "150000.00"
    async with sf() as s:
        assert (await s.get(Deal, sd.top_deal)).kp_status == "pending"


# F4 ------------------------------------------------------------------------------------------------

async def test_invalid_login_writes_nothing(env):
    app, client, sd, sf = env
    assert (await _login(client, password="nope")).status_code == 401
    assert (await _login(client, login="intruder")).status_code == 401
    async with sf() as s:
        assert await s.scalar(select(func.count(User.id))) == 0
    assert (await _login(client)).status_code == 200
    assert (await _login(client)).status_code == 200  # second login: upsert, no unique violation
    async with sf() as s:
        users = (await s.scalars(select(User))).all()
        assert [u.login for u in users] == ["jury"] and auth.verify_password("s3cret", users[0].password_hash)


# F5 ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cookie", [
    "jury.9999999999.éé", "garbage", "a.b.c.d", "jury.abc.9999999999.zz", "...", "jury..9999999999.",
])
async def test_malformed_cookie_is_401(env, cookie):
    app, client, *_ = env
    r = await client.get("/api/deals", headers=[(b"cookie", f"mprobot_session={cookie}".encode())])
    assert r.status_code == 401


def test_read_token_never_raises_on_non_ascii():
    assert auth.read_token(b"k" * 32, "jury.v.9999999999.é") is None


@pytest.mark.parametrize("change", [{"web_password": "rotated"}, {"web_login": "other"}])
async def test_changing_credentials_invalidates_old_cookies(env, tmp_path, database_url, change):
    app, client, *_ = env
    assert (await _login(client)).status_code == 200
    assert (await client.get("/api/deals")).status_code == 200
    app.state.settings = _settings(database_url, tmp_path, **change)
    assert (await client.get("/api/deals")).status_code == 401


def test_empty_session_secret_warns_once(caplog, monkeypatch, database_url):
    monkeypatch.setattr(auth, "_warned_no_secret", False)
    monkeypatch.delenv("WEB_SESSION_SECRET", raising=False)
    s = Settings(database_url=database_url, web_session_secret="")
    with caplog.at_level(logging.WARNING, logger="mprobot.web.auth"):
        a, b = auth.session_secret(s), auth.session_secret(s)
    assert a == b and len([r for r in caplog.records if r.name == "mprobot.web.auth"]) == 1


# F7 ------------------------------------------------------------------------------------------------

async def test_value_nmc_is_ex_vat_and_skips_unknown_vat(env):
    app, client, sd, sf = env
    await _login(client)
    st = Stats.model_validate((await client.get("/api/stats")).json())
    assert st.value_nmc == Decimal("151229.51")  # 184500 с НДС / 1.22
    assert (await client.put("/api/settings", json={"fit_threshold": 0})).status_code == 200
    st = Stats.model_validate((await client.get("/api/stats")).json())
    assert st.value_nmc == Decimal("241229.51") and st.value_nmc_vat_unknown == 0  # + 90000 без НДС
    async with sf() as s:
        await s.execute(update(Lot).where(Lot.title.like("Права%")).values(nmc_with_vat=None))
        await s.commit()
    st = Stats.model_validate((await client.get("/api/stats")).json())
    assert st.value_nmc == Decimal("151229.51") and st.value_nmc_vat_unknown == 1


# F8 ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("pct", ["-1", "100.01", "250"])
async def test_vendor_discount_out_of_range_is_422(env, pct):
    app, client, *_ = env
    await _login(client)
    r = await client.put("/api/settings", json={"vendor_discounts": {"Kaspersky": pct}})
    assert r.status_code == 422
    assert (await client.get("/api/settings")).json()["vendor_discounts"] == {}


async def test_vendor_discount_bounds_accepted(env):
    app, client, *_ = env
    await _login(client)
    r = await client.put("/api/settings", json={"vendor_discounts": {"A": "0", "B": "100"}})
    assert r.status_code == 200 and r.json()["vendor_discounts"] == {"A": "0", "B": "100"}
