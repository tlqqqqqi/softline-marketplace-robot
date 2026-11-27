"""«Прочитать документы»: POST/GET /api/deals/{id}/read-docs and DealDetail.docs_read, on a seeded DB."""

from __future__ import annotations

from sqlalchemy import select

from mprobot.core import docs_read, stages
from mprobot.db.models import Analysis, Lot
from mprobot.web.schemas import DealDetail, DocsReadOut
from tests.web.test_api import ctx  # noqa: F401 - the seeded app + logged-in client fixture


async def test_read_docs_needs_login(ctx):  # noqa: F811
    _, anon, sd, _ = ctx
    assert (await anon.post(f"/api/deals/{sd.top_deal}/read-docs")).status_code == 401
    assert (await anon.get(f"/api/deals/{sd.top_deal}/read-docs")).status_code == 401


async def test_never_read_deal_shows_never(ctx):  # noqa: F811
    client, _, sd, _ = ctx
    detail = DealDetail.model_validate((await client.get(f"/api/deals/{sd.top_deal}")).json())
    assert detail.docs_read.state == "never" and detail.docs_read.docs == []


async def test_request_queues_resets_the_stage_and_is_idempotent(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    r = await client.post(f"/api/deals/{sd.top_deal}/read-docs")
    assert r.status_code == 202, r.text
    out = DocsReadOut.model_validate(r.json())
    assert out.state == "queued" and out.requested_at is not None
    again = await client.post(f"/api/deals/{sd.top_deal}/read-docs")
    assert again.status_code == 202 and again.json()["state"] == "queued"
    async with sf() as s:
        lot = await s.get(Lot, sd.top_lot)
        assert lot.stage == stages.CLASSIFIED  # the worker reads it, then match + score run again
        rows = (await s.execute(select(Analysis).where(Analysis.task == docs_read.REQUEST_TASK))).scalars().all()
        assert len(rows) == 1 and rows[0].result["requested_by"] == "jury"
    detail = (await client.get(f"/api/deals/{sd.top_deal}")).json()
    assert detail["docs_read"]["state"] == "queued"


async def test_finished_read_shows_documents_facts_and_quotes(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        s.add(Analysis(lot_id=lot.id, task="read_docs", prompt_version="read_docs_v1", lot_hash=lot.content_hash,
                       result={"status": "ok", "facts": {"payment_type": "postpay", "payment_days": 5,
                                                         "contract_format": "supplier_template",
                                                         "tz_complexity": "complex", "training": True},
                               "filled_from_docs": ["contract_format"], "doc_risks": ["штраф 10%"],
                               "docs": [{"index": 0, "name": "ТЗ.docx", "url": "https://fixture.example/tz",
                                         "kind": "docx", "error": None},
                                        {"index": 1, "name": "Старый.doc", "url": "https://fixture.example/o",
                                         "kind": "doc", "error": "unsupported"},
                                        {"index": 2, "name": "Скан.pdf", "url": "https://fixture.example/s",
                                         "kind": "pdf", "error": "no_text"},
                                        {"index": 3, "name": "Архив.zip", "url": "https://fixture.example/z",
                                         "kind": None, "error": "download: GET -> 404"}],
                               "quotes": [{"field": "contract_format", "quote": "по договору поставщика",
                                           "doc_index": 0, "name": "ТЗ.docx", "url": "https://fixture.example/tz"}]}))
    out = DocsReadOut.model_validate((await client.get(f"/api/deals/{sd.top_deal}/read-docs")).json())
    assert out.state == "ok" and out.finished_at is not None
    assert [(d.name, d.ok, d.error) for d in out.docs] == [
        ("ТЗ.docx", True, None), ("Старый.doc", False, "формат не поддерживается"),
        ("Скан.pdf", False, "пусто"), ("Архив.zip", False, "не скачался")]
    facts = {f.key: f for f in out.facts}
    assert facts["payment"].value == "постоплата 5 дн."
    assert facts["contract"].value == "договор поставщика" and facts["contract"].from_docs
    assert facts["contract"].quote == "по договору поставщика" and facts["contract"].source_name == "ТЗ.docx"
    assert facts["tz_complexity"].value == "сложное: обучение"
    assert out.risks == ["штраф 10%"]


async def test_skipped_lot_explains_why(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    async with sf() as s, s.begin():
        lot = await s.get(Lot, sd.top_lot)
        s.add(Analysis(lot_id=lot.id, task="read_docs", prompt_version="read_docs_v1", lot_hash=lot.content_hash,
                       result={"status": "skipped_not_promising", "facts": {}, "docs": []}))
    out = (await client.get(f"/api/deals/{sd.top_deal}/read-docs")).json()
    assert out["state"] == "never" and "не проходит отбор" in out["note"]


async def test_deal_without_documents_is_refused(ctx):  # noqa: F811
    client, _, sd, _ = ctx
    r = await client.post(f"/api/deals/{sd.mid_deal}/read-docs")
    assert r.status_code == 422
    assert (await client.get(f"/api/deals/{sd.mid_deal}/read-docs")).json()["state"] == "no_docs"


async def test_unknown_deal_is_404(ctx):  # noqa: F811
    client, *_ = ctx
    assert (await client.post("/api/deals/999999/read-docs")).status_code == 404
    assert (await client.get("/api/deals/999999/read-docs")).status_code == 404
