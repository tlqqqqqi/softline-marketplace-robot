"""Every API endpoint on a seeded database, through the real ASGI app."""

from __future__ import annotations

import io
from decimal import Decimal

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.core.score import Facts
from mprobot.db.models import Analysis, Deal, Lot, Quote, QuoteLine
from mprobot.web.app import create_app
from mprobot.web.export import payment_label, tz_label
from mprobot.web.schemas import DealDetail, DealList, ExcludedList, PlatformOut, SettingsOut, Stats
from tests.web.seed import seed


async def fake_reviser(session, quote_id, line_id, unit_price, *, by):
    """Stands in for mprobot.kp.quote: copies the quote as revision + 1 with one line overridden."""
    old = await session.get(Quote, quote_id)
    lines = (await session.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote_id))).all()
    new = Quote(deal_id=old.deal_id, revision=old.revision + 1, status="draft", source="manager",
                lot_hash=old.lot_hash, validity_days=old.validity_days, created_by=by)
    old.status = "superseded"
    session.add(new)
    await session.flush()
    total = Decimal(0)
    for ln in lines:
        price = unit_price if ln.id == line_id else ln.unit_price
        ex = (price * ln.qty).quantize(Decimal("0.01"))
        total += ex
        session.add(QuoteLine(quote_id=new.id, position=ln.position, lot_item_id=ln.lot_item_id, offer_id=ln.offer_id,
                              sku=ln.sku, name=ln.name, qty=ln.qty, unit=ln.unit, catalog_price=ln.catalog_price,
                              vat=ln.vat, vat_mode=ln.vat_mode, override_price=price if ln.id == line_id else None,
                              unit_price=price, line_ex_vat=ex, line_vat=Decimal(0), line_total=ex))
    new.total_ex_vat = new.total_with_vat = total
    new.vat_total = Decimal(0)
    await session.flush()
    return new.id


@pytest.fixture
async def ctx(session_factory, tmp_path, database_url):
    settings = Settings(database_url=database_url, data_dir=tmp_path, web_login="jury", web_password="s3cret",
                        web_session_secret="k" * 32, fit_threshold=4, public_base_url="https://robot.example")
    seeded = await seed(session_factory, tmp_path)
    app = create_app(settings=settings, session_factory=session_factory, quote_reviser=fake_reviser)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as anon:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            r = await client.post("/api/login", json={"login": "jury", "password": "s3cret"})
            assert r.status_code == 200, r.text
            yield client, anon, seeded, session_factory


PROTECTED = ["/api/deals", "/api/deals/1", "/api/excluded", "/api/stats", "/api/platforms", "/api/settings",
             "/api/export.xlsx", "/api/files/1"]


async def test_auth_required_except_health_and_login(ctx):
    client, anon, *_ = ctx
    for path in PROTECTED:
        assert (await anon.get(path)).status_code == 401, path
    assert (await anon.get("/api/health")).status_code == 200
    assert (await anon.post("/api/login", json={"login": "jury", "password": "nope"})).status_code == 401
    assert (await anon.post("/api/deals/1/kp")).status_code == 401
    anon.cookies.set("mprobot_session", "jury.9999999999.forged")
    assert (await anon.get("/api/deals")).status_code == 401


async def test_logout_drops_session(ctx):
    client, *_ = ctx
    assert (await client.post("/api/logout")).status_code == 200
    assert (await client.get("/api/deals")).status_code == 401


async def test_deals_ranked_and_threshold_from_settings(ctx):
    client, _, sd, _ = ctx
    body = DealList.model_validate((await client.get("/api/deals")).json())
    assert body.min_fit == 4 and [d.id for d in body.items] == [sd.top_deal]
    body = DealList.model_validate((await client.get("/api/deals", params={"min_fit": 0})).json())
    assert [d.id for d in body.items] == [sd.top_deal, sd.mid_deal] and body.total == 2
    assert body.items[0].platform_title == "Тестовая площадка" and body.items[0].hours_left > 100


async def test_deals_filter_by_exact_fit_set(ctx):
    client, _, sd, _ = ctx
    all_items = DealList.model_validate((await client.get("/api/deals", params={"min_fit": 0})).json()).items
    met = {d.id: d.met for d in all_items}
    top, mid = met[sd.top_deal], met[sd.mid_deal]
    assert top != mid
    r = await client.get("/api/deals", params=[("fit", str(mid))])
    assert [d["id"] for d in r.json()["items"]] == [sd.mid_deal]
    r = await client.get("/api/deals", params={"fit": f"{top},{mid}"})
    assert {d["id"] for d in r.json()["items"]} == {sd.top_deal, sd.mid_deal}
    assert (await client.get("/api/deals", params={"fit": "9"})).status_code == 422


async def test_deal_list_items_carry_criteria(ctx):
    client, _, sd, _ = ctx
    body = DealList.model_validate((await client.get("/api/deals", params={"min_fit": 0})).json())
    mid = next(d for d in body.items if d.id == sd.mid_deal)
    assert [c.code for c in mid.criteria] == ["C1", "C2", "C3", "C4", "C5"]
    assert mid.criteria[0].title == "Оплата" and mid.criteria[0].state == "fail"
    assert mid.criteria[1].state == "unknown" and mid.criteria[1].why


async def test_deals_filter_by_platform_and_query(ctx):
    client, _, sd, _ = ctx
    r = await client.get("/api/deals", params={"min_fit": 0, "platform": "other"})
    assert [d["id"] for d in r.json()["items"]] == [sd.mid_deal]
    r = await client.get("/api/deals", params={"min_fit": 0, "q": "kaspersky"})
    assert [d["id"] for d in r.json()["items"]] == [sd.top_deal]


async def test_deal_detail(ctx):
    client, _, sd, _ = ctx
    r = await client.get(f"/api/deals/{sd.top_deal}")
    assert r.status_code == 200, r.text
    d = DealDetail.model_validate(r.json())
    assert d.evidence["nmc"].quote == "НМЦ: 184500.00"
    assert [c.code for c in d.criteria] == ["C1", "C2", "C3", "C4", "C5"] and d.met == 5
    assert [c.code for c in d.hard_checks] == ["H1", "H2", "H3", "H4", "H5"]
    assert d.items[0].match.sku == "KL4867RAQFR" and d.items[0].match.confidence == pytest.approx(0.93)
    assert d.items[0].match.alternatives[0].offer_id == "140182"
    assert d.items[1].match.offer_id is None and d.items[1].match.needs_check
    assert d.margin_detail.margin == Decimal("23625.00") and d.margin_detail.headroom == Decimal("27000.00")
    assert d.quote.revision == 1 and {f.kind for f in d.quote.files} == {"docx", "pdf"}
    assert d.quote.files[0].url.startswith("/api/files/")
    assert (await client.get("/api/deals/999999")).status_code == 404


async def test_mid_deal_unknown_checks_are_explicit(ctx):
    client, _, sd, _ = ctx
    d = DealDetail.model_validate((await client.get(f"/api/deals/{sd.mid_deal}")).json())
    assert [c.state for c in d.hard_checks] == ["pass", "pass", "unknown", "unknown", "unknown"]
    assert d.criteria[0].state == "fail" and d.criteria[1].state == "unknown" and d.quote is None


async def test_line_price_edit_creates_revision(ctx):
    client, _, sd, _ = ctx
    r = await client.patch(f"/api/deals/{sd.top_deal}/lines/{sd.line_ids[0]}", json={"unit_price": "3000.00"})
    assert r.status_code == 200, r.text
    q = r.json()
    assert q["revision"] == 2 and q["total_ex_vat"] == "150000.00" and q["lines"][0]["override_price"] == "3000.00"
    d = (await client.get(f"/api/deals/{sd.top_deal}")).json()
    assert d["quote"]["revision"] == 2
    bad = await client.patch(f"/api/deals/{sd.mid_deal}/lines/{sd.line_ids[0]}", json={"unit_price": "1"})
    assert bad.status_code == 404
    neg = await client.patch(f"/api/deals/{sd.top_deal}/lines/{sd.line_ids[0]}", json={"unit_price": "-1"})
    assert neg.status_code == 422


async def test_request_kp_marks_pending(ctx):
    client, _, sd, sf = ctx
    r = await client.post(f"/api/deals/{sd.mid_deal}/kp")
    assert r.status_code == 202 and r.json() == {"deal_id": sd.mid_deal, "kp_status": "pending"}
    async with sf() as s:
        assert (await s.get(Deal, sd.mid_deal)).kp_status == "pending"


async def test_draft_is_created_now_for_the_kp_dialog(ctx):
    client, anon, sd, _ = ctx
    assert (await anon.post(f"/api/deals/{sd.mid_deal}/kp/draft")).status_code == 401
    assert (await client.post("/api/deals/999999/kp/draft")).status_code == 404
    r = await client.post(f"/api/deals/{sd.mid_deal}/kp/draft")
    assert r.status_code == 201, r.text
    d = (await client.get(f"/api/deals/{sd.mid_deal}")).json()
    assert d["quote"]["revision"] == r.json()["revision"] and d["quote"]["source"] == "manager"
    assert d["quote"]["lines"] and d["kp_status"] != "pending"  # opening the dialog queues no build
    again = await client.post(f"/api/deals/{sd.mid_deal}/kp/draft")  # e.g. a second tab: the draft is reused
    assert again.status_code == 201 and again.json()["revision"] == r.json()["revision"]


async def test_file_download(ctx):
    client, _, sd, _ = ctx
    r = await client.get(f"/api/files/{sd.pdf_file}")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 fake"
    assert r.headers["content-type"] == "application/pdf"
    assert (await client.get("/api/files/999999")).status_code == 404


async def test_excluded(ctx):
    client, _, sd, _ = ctx
    body = ExcludedList.model_validate((await client.get("/api/excluded")).json())
    assert body.total == 1 and body.items[0].lot_id == sd.excluded_lot and body.items[0].reason == "H1: не ПО"
    assert body.items[0].category == "not_software" and body.items[0].category_label == "Не ПО"
    counts = {c.key: c.count for c in body.categories}
    assert list(counts) == ["nmc", "deadline", "not_software", "tender", "msp", "manual", "other"]
    assert counts["not_software"] == 1 and sum(counts.values()) == 1


async def _exclude(sf, lot_id, reason, hard):
    async with sf() as s, s.begin():
        lot = await s.get(Lot, lot_id)
        lot.stage, lot.excluded_reason, lot.hard_checks = "excluded", reason, hard


async def test_excluded_grouped_and_filtered_by_category(ctx):
    client, _, sd, sf = ctx
    await _exclude(sf, sd.top_lot, "НМЦ 1 200 000 ₽ выше лимита 1 000 000 ₽", {"H2": "fail"})
    body = ExcludedList.model_validate((await client.get("/api/excluded")).json())
    assert [x.category for x in body.items] == ["nmc", "not_software"]  # category order, then date
    one = ExcludedList.model_validate((await client.get("/api/excluded?category=nmc")).json())
    assert [x.lot_id for x in one.items] == [sd.top_lot] and one.total == 1
    assert {c.key: c.count for c in one.categories}["not_software"] == 1  # counts ignore the filter
    assert (await client.get("/api/excluded?category=bogus")).status_code == 422


async def test_restore_returns_a_lot_to_the_deals(ctx):
    client, anon, sd, sf = ctx
    assert (await anon.post(f"/api/lots/{sd.top_lot}/restore")).status_code == 401
    assert (await client.post("/api/lots/999999/restore")).status_code == 404
    assert (await client.post(f"/api/lots/{sd.top_lot}/restore")).status_code == 409  # not excluded

    await _exclude(sf, sd.top_lot, "закупка только для МСП", {"H1": "pass", "H4": "fail"})
    assert sd.top_deal not in [d["id"] for d in (await client.get("/api/deals?min_fit=0")).json()["items"]]
    r = await client.post(f"/api/lots/{sd.top_lot}/restore")
    assert r.status_code == 200, r.text
    assert r.json() == {"lot_id": sd.top_lot, "stage": "matched", "deal_id": sd.top_deal, "restored": True}
    again = await client.post(f"/api/lots/{sd.top_lot}/restore")  # idempotent
    assert again.status_code == 200 and again.json()["restored"] is False
    assert (await client.get("/api/excluded")).json()["total"] == 1
    async with sf() as s:
        lot = await s.get(Lot, sd.top_lot)
        assert lot.stage == "matched" and lot.excluded_reason is None
        assert lot.raw["manual_restore"]["by"] == "jury" and lot.raw["manual_restore"]["codes"] == ["H4"]
    d = DealDetail.model_validate((await client.get(f"/api/deals/{sd.top_deal}")).json())
    h4 = next(c for c in d.hard_checks if c.code == "H4")
    assert h4.state == "fail" and h4.why.startswith("возвращено вручную")


async def test_stats(ctx):
    client, *_ = ctx
    st = Stats.model_validate((await client.get("/api/stats")).json())
    assert st.funnel.scanned == 4 and st.funnel.qualified == 2 and st.funnel.five_of_five == 1 and st.funnel.kp == 1
    assert st.funnel.software == 2
    per = {p.platform: p for p in st.per_platform}
    assert per["fixture"].found == 10 and per["fixture"].new == 4 and per["other"].errors == 3
    assert st.platforms_active == 2 and st.hours_saved_per_week == 6
    assert st.value_margin == Decimal("23625.00") and st.llm_calls == 1


async def test_stats_leave_retro_replays_out(ctx):
    client, _, _, sf = ctx
    async with sf() as s:
        deal = (await s.scalars(select(Deal).where(Deal.met == 5))).first()
        lot = await s.get(Lot, deal.lot_id)
        lot.raw = {**(lot.raw or {}), "retro": True}
        await s.commit()
    st = Stats.model_validate((await client.get("/api/stats")).json())
    assert st.funnel.scanned == 3 and st.funnel.five_of_five == 0 and st.funnel.qualified == 1


async def test_platforms(ctx):
    client, *_ = ctx
    rows = [PlatformOut.model_validate(p) for p in (await client.get("/api/platforms")).json()]
    by = {p.name: p for p in rows}
    assert by["other"].last_error == "timeout" and by["other"].last_run.status == "partial"
    assert by["fixture"].lots_total == 2


async def test_platform_counts_leave_retro_replays_out(ctx):
    client, _, _, sf = ctx
    async with sf() as s:
        lot = (await s.scalars(select(Lot).where(Lot.platform == "fixture"))).first()
        lot.raw = {**(lot.raw or {}), "retro": True}
        await s.commit()
    by = {p["name"]: p for p in (await client.get("/api/platforms")).json()}
    assert by["fixture"]["lots_total"] == 1 and by["fixture"]["lots_24h"] <= 1


async def test_settings_roundtrip_and_threshold_refilters(ctx):
    client, *_ = ctx
    s = SettingsOut.model_validate((await client.get("/api/settings")).json())
    assert s.fit_threshold == 4 and s.default_discount_pct == Decimal("15")
    r = await client.put("/api/settings", json={"fit_threshold": 3, "vendor_discounts": {"Kaspersky": "20"}})
    assert r.status_code == 200
    s = SettingsOut.model_validate(r.json())
    assert s.fit_threshold == 3 and s.vendor_discounts == {"Kaspersky": Decimal("20")}
    assert len((await client.get("/api/deals")).json()["items"]) == 2
    assert (await client.put("/api/settings", json={"fit_threshold": 9})).status_code == 422


async def test_export_workbook(ctx):
    client, *_ = ctx
    r = await client.get("/api/export.xlsx")
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["Топ", "Все подходящие", "Исключённые", "Площадки"]
    top = wb["Топ"]
    header = [c.value for c in top[1]]
    assert header[:3] == ["Приоритет", "Соответствие", "Площадка"] and "КП" in header and "Ссылка" in header
    assert top.freeze_panes == "A2" and top.auto_filter.ref
    assert top.max_row == 2
    link_col = header.index("Ссылка") + 1
    assert top.cell(2, link_col).hyperlink.target == "https://fixture.example/lots/FX-1"
    kp_col = header.index("КП") + 1
    assert top.cell(2, kp_col).hyperlink.target.startswith("https://robot.example/api/files/")
    assert wb["Все подходящие"].max_row == 3
    assert wb["Исключённые"].max_row == 2 and wb["Площадки"].max_row == 3


async def test_export_has_inn_payment_and_tz(ctx):
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        s.add(Analysis(lot_id=lot.id, task="read_docs", prompt_version="t", lot_hash=lot.content_hash,
                       result={"facts": {"payment_type": "postpay", "payment_days": 10, "tz_complexity": "simple"}}))
        s.add(Analysis(lot_id=lot.id, task="classify", prompt_version="t", lot_hash="stale".ljust(64, "0"),
                       result={"payment_type": "prepay"}))  # made from older content: ignored
    wb = load_workbook(io.BytesIO((await client.get("/api/export.xlsx")).content))
    top = wb["Топ"]
    row = dict(zip([c.value for c in top[1]], [c.value for c in top[2]], strict=True))
    assert row["ИНН заказчика"] == "7701234567"
    assert row["Оплата"] == "постоплата, 10 дн."
    assert row["Техническое задание"] == "есть, простое"


def test_payment_and_tz_labels():
    assert payment_label(Facts(payment_type="prepay")) == "предоплата"
    assert payment_label(Facts(payment_type="mixed")) == "аванс + постоплата"
    assert payment_label(Facts()) == "не раскрыто"
    assert tz_label([], Facts()) == "нет документов"
    assert tz_label([{"name": "Проект договора.docx"}], Facts()) == "нет отдельного файла"
    assert tz_label([{"name": "Техническое задание на поставку.pdf"}], Facts(tz_complexity="complex")) == \
        "есть, сложное"
    assert tz_label([{"name": "Описание объекта закупки.docx"}], Facts()) == "есть"
    assert tz_label([{"name": "ТЗ_лицензии.xlsx"}], Facts()) == "есть"
    assert tz_label([{"name": "Отзывы.docx"}], Facts()) == "нет отдельного файла"


async def test_prices_by_position(ctx):
    client, _, sd, _ = ctx
    r = await client.patch(f"/api/deals/{sd.top_deal}/prices", json={"lines": [{"position": 0, "unit_price": "3100"}]})
    assert r.status_code == 200 and r.json()["revision"] == 2 and r.json()["total_ex_vat"] == "155000.00"


async def test_spa_served_with_client_route_fallback(tmp_path, database_url):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<div id=app></div>")
    (tmp_path / "assets" / "a.js").write_text("console.log(1)")
    app = create_app(settings=Settings(database_url=database_url), spa_dir=tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/")).text == "<div id=app></div>"
        assert (await c.get("/deals/5")).text == "<div id=app></div>"
        assert (await c.get("/assets/a.js")).text == "console.log(1)"
        assert (await c.get("/api/nope")).status_code == 404


async def test_me(ctx):
    client, anon, *_ = ctx
    assert (await client.get("/api/me")).json() == {"login": "jury"}
    assert (await anon.get("/api/me")).status_code == 401


async def test_export_choice_of_deals_and_sheets(ctx):
    client, *_ = ctx
    deals = (await client.get("/api/deals", params={"min_fit": 0})).json()["items"]
    first = deals[0]
    r = await client.get("/api/export.xlsx", params={"sheets": "all,platforms", "fit": str(first["met"])})
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["Все подходящие", "Площадки"]
    same = [d for d in deals if d["met"] == first["met"]]
    assert wb["Все подходящие"].max_row == 1 + len(same)
    header = [c.value for c in wb["Все подходящие"][1]]
    assert "ИНН заказчика" in header and "Техническое задание" in header
    r = await client.get("/api/export.xlsx", params={"sheets": "all", "ids": str(first["id"])})
    assert load_workbook(io.BytesIO(r.content))["Все подходящие"].max_row == 2
    assert (await client.get("/api/export.xlsx", params={"sheets": "bogus"})).status_code == 422
    assert (await client.get("/api/export.xlsx", params={"fit": "x"})).status_code == 422


async def test_export_refuses_a_malformed_selection(ctx):
    client, *_ = ctx
    for params in ({"fit": "6"}, {"fit": "-1"}, {"fit": "5,9"}, {"ids": "0"}, {"ids": "-3"}, {"ids": "1,0"},
                   {"fit": ","}, {"ids": " "}):
        r = await client.get("/api/export.xlsx", params=params)
        assert r.status_code == 422, (params, r.status_code)
    for params in ({"fit": "0,5"}, {"ids": "1"}):
        assert (await client.get("/api/export.xlsx", params=params)).status_code == 200, params


async def test_retro_lots_stay_out_of_the_working_list_and_excel(ctx):
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        lot.raw = {**(lot.raw or {}), "retro": True}
    body = DealList.model_validate((await client.get("/api/deals", params={"min_fit": 0})).json())
    assert sd.top_deal not in [d.id for d in body.items]
    wb = load_workbook(io.BytesIO((await client.get("/api/export.xlsx")).content))
    assert wb["Все подходящие"].max_row == 2  # header + the one live deal


async def test_retro_excluded_lots_stay_out_of_the_mailed_workbook(ctx):
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.excluded_lot)
        lot.raw = {**(lot.raw or {}), "retro": True}
    wb = load_workbook(io.BytesIO((await client.get("/api/export.xlsx")).content))
    assert wb["Исключённые"].max_row == 1  # the header only: the replayed lot is not mailed
