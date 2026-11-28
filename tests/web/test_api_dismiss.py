"""«Убрать в архив»: a manager removes a deal by hand (with a reason); «Вернуть в сделки» brings it back."""

from __future__ import annotations

import io

from openpyxl import load_workbook

from mprobot.db.models import Deal, Lot
from mprobot.web.schemas import ExcludedList
from tests.web.test_api import ctx  # noqa: F401 - the seeded app + logged-in client fixture


async def _deal_ids(client) -> list[int]:
    return [d["id"] for d in (await client.get("/api/deals?min_fit=0")).json()["items"]]


async def _export_titles(client, sheet: str) -> list[str]:
    r = await client.get("/api/export.xlsx")
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(r.content))[sheet]
    header = [c.value for c in ws[1]]
    col = header.index("Наименование") + 1
    return [ws.cell(i, col).value for i in range(2, ws.max_row + 1)]


async def test_dismiss_needs_login_a_known_reason_and_a_deal(ctx):  # noqa: F811
    client, anon, sd, _ = ctx
    assert (await anon.post(f"/api/deals/{sd.top_deal}/dismiss", json={"reason": "not_ours"})).status_code == 401
    assert (await client.post("/api/deals/999999/dismiss", json={"reason": "not_ours"})).status_code == 404
    assert (await client.post(f"/api/deals/{sd.top_deal}/dismiss", json={"reason": "bogus"})).status_code == 422
    r = await client.post(f"/api/deals/{sd.top_deal}/dismiss", json={"reason": "other", "note": "x" * 501})
    assert r.status_code == 422


async def test_dismiss_moves_the_deal_to_the_archive_and_restore_brings_it_back(ctx):  # noqa: F811
    client, _, sd, sf = ctx
    async with sf() as s:
        title = (await s.get(Lot, sd.top_lot)).title
    assert sd.top_deal in await _deal_ids(client)
    assert title in await _export_titles(client, "Все подходящие")

    r = await client.post(f"/api/deals/{sd.top_deal}/dismiss",
                          json={"reason": "unprofitable", "note": "  маржа съедена доставкой  "})
    assert r.status_code == 200, r.text
    assert r.json() == {"lot_id": sd.top_lot, "deal_id": sd.top_deal, "dismissed": True}

    assert sd.top_deal not in await _deal_ids(client)
    assert title not in await _export_titles(client, "Все подходящие")
    assert title in await _export_titles(client, "Исключённые")
    archive = ExcludedList.model_validate((await client.get("/api/excluded")).json())
    item = next(x for x in archive.items if x.lot_id == sd.top_lot)
    assert (item.category, item.category_label) == ("manual", "Убрано вручную")
    assert item.reason == "Убрано вручную: Невыгодно - маржа съедена доставкой"
    assert {c.key: c.count for c in archive.categories}["manual"] == 1
    async with sf() as s:
        lot = await s.get(Lot, sd.top_lot)
        md = lot.raw["manual_dismiss"]
        assert md["by"] == "jury" and md["reason"] == "unprofitable" and md["note"] == "маржа съедена доставкой"
        assert md["at"]
        assert lot.stage == "excluded"
        assert (await s.get(Deal, sd.top_deal)).met is None  # the deal row stays, neutralised

    again = await client.post(f"/api/deals/{sd.top_deal}/dismiss", json={"reason": "not_ours"})
    assert again.status_code == 200 and again.json()["dismissed"] is False  # already in the archive

    r = await client.post(f"/api/lots/{sd.top_lot}/restore")
    assert r.status_code == 200 and r.json()["restored"] is True
    async with sf() as s:
        lot = await s.get(Lot, sd.top_lot)
        assert "manual_dismiss" not in lot.raw and lot.excluded_reason is None and lot.stage != "excluded"
        assert lot.raw["manual_restore"]["codes"] == []  # no hard check is waived by undoing a manual removal
        assert lot.raw["manual_restore"]["reason"].startswith("Убрано вручную")


async def test_dismiss_without_a_note_uses_the_reason_label(ctx):  # noqa: F811
    client, _, sd, _ = ctx
    r = await client.post(f"/api/deals/{sd.top_deal}/dismiss", json={"reason": "no_time"})
    assert r.status_code == 200
    archive = ExcludedList.model_validate((await client.get("/api/excluded?category=manual")).json())
    assert [x.reason for x in archive.items] == ["Убрано вручную: Не успеваем"]
