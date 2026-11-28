"""Deal page «Дополнительные условия» (card fields + verified document conditions + document summaries) and
repeated parts of joined card fields shown once."""

from __future__ import annotations

from mprobot.db.models import Analysis, Lot
from mprobot.web.schemas import DealDetail
from tests.web.test_api import ctx  # noqa: F401 - the seeded app + logged-in client fixture

ADDRESS = "г Калининград, пл Гуськова, д 1"


async def _detail(client, deal_id) -> DealDetail:
    r = await client.get(f"/api/deals/{deal_id}")
    assert r.status_code == 200, r.text
    return DealDetail.model_validate(r.json())


async def test_old_rows_with_repeated_parts_render_clean(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        lot.delivery_text = f"{ADDRESS} | {ADDRESS.upper()}"
        lot.customer_name = 'АО "Янтарь" | АО  "Янтарь"'
    d = await _detail(client, sd.top_deal)
    assert d.delivery_text == ADDRESS
    assert d.customer_name == 'АО "Янтарь"'
    listed = (await client.get("/api/deals?min_fit=0")).json()["items"]
    assert next(x for x in listed if x["id"] == sd.top_deal)["customer_name"] == 'АО "Янтарь"'


async def test_card_only_lot_shows_its_card_conditions_without_a_read(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        lot.delivery_text = f"{ADDRESS}, в течение 5 рабочих дней; {ADDRESS}, в течение 5 рабочих дней"
        lot.kp_validity_text = "КП действует не ранее чем до 30.12.2026"
        lot.requirements_text = None
    x = (await _detail(client, sd.top_deal)).extra_conditions
    assert [(c.source, c.label, c.text) for c in x.conditions] == [
        ("card", "Поставка", f"{ADDRESS}, в течение 5 рабочих дней"),
        ("card", "Срок действия КП", "КП действует не ранее чем до 30.12.2026")]
    assert x.doc_summaries == []


async def test_read_documents_add_quoted_conditions_and_summaries(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        lot.delivery_text = lot.kp_validity_text = lot.requirements_text = None
        s.add(Analysis(lot_id=lot.id, task="read_docs", prompt_version="read_docs_v2", lot_hash=lot.content_hash,
                       result={"status": "ok", "facts": {}, "docs": [],
                               "conditions": [{"text": "Пени 0,1% в день за просрочку", "quote": "пени 0,1%",
                                               "name": "Договор.docx", "url": "https://fixture.example/d"},
                                              {"text": "без цитаты", "quote": ""}],
                               "doc_summaries": [{"name": "Договор.docx", "url": "https://fixture.example/d",
                                                  "summary": "Проект договора поставки: пени за просрочку."}]}))
        # a read of an older lot version is not shown
        s.add(Analysis(lot_id=lot.id, task="read_docs", prompt_version="read_docs_v2", lot_hash="0" * 64,
                       result={"status": "ok", "conditions": [{"text": "старое", "quote": "старое"}]}))
    x = (await _detail(client, sd.top_deal)).extra_conditions
    assert [(c.source, c.text, c.quote, c.source_name) for c in x.conditions] == [
        ("docs", "Пени 0,1% в день за просрочку", "пени 0,1%", "Договор.docx")]
    assert [(s.name, s.summary) for s in x.doc_summaries] == [
        ("Договор.docx", "Проект договора поставки: пени за просрочку.")]


async def test_condition_flags_from_the_card_and_the_documents(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    x = (await _detail(client, sd.top_deal)).extra_conditions
    assert [(f.key, f.state) for f in x.flags] == [
        ("delivery_included", "unknown"), ("no_counter_terms", "unknown"), ("extra_requirements", "unknown")]
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        lot.raw = {**(lot.raw or {}), "card_conditions": {"no_counter_terms": {"value": True,
                                                                               "quote": "только условия заказчика"}}}
        s.add(Analysis(lot_id=lot.id, task="read_docs", prompt_version="read_docs_v2", lot_hash=lot.content_hash,
                       result={"status": "ok", "facts": {}, "docs": [],
                               "conditions": [{"text": "Доставка за счёт поставщика",
                                               "quote": "Цена включает стоимость доставки",
                                               "name": "Договор.docx", "url": "https://fixture.example/d"}]}))
    flags = {f.key: f for f in (await _detail(client, sd.top_deal)).extra_conditions.flags}
    assert (flags["delivery_included"].state, flags["delivery_included"].source) == ("yes", "docs")
    assert flags["delivery_included"].quote == "Цена включает стоимость доставки"
    assert flags["delivery_included"].source_name == "Договор.docx"
    assert (flags["no_counter_terms"].state, flags["no_counter_terms"].source) == ("yes", "card")
    assert flags["extra_requirements"].state == "unknown" and flags["extra_requirements"].hint
