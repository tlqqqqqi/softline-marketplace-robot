"""Showcase «Идеальные заявки»: read-only API under /api/public, behind the same login as the rest of /api
(no session -> 401; there is no anonymous access).

Strictly scoped: every query here filters on `lots.raw @> {"reference": true}` (set only by
`python -m mprobot.retro ... --reference` or `python -m mprobot.retro mark <lot id>`) and on a lot that is not
excluded. Anything else answers 404, never 403, so the showcase does not reveal which ids exist. There are no
mutations, no settings, stats, platforms or excluded lists here. The store's cost and margin are internal and
are blanked; КП files are served only for the deal's current quote.

    GET /api/public/deals             -> PublicDealList (the deal list fields + per-criterion state/why)
    GET /api/public/deals/{id}        -> DealDetail (read-only use; file urls point at /api/public/files)
    GET /api/public/files/{file_id}   -> the КП file of a reference deal's current quote
"""

from __future__ import annotations

import mimetypes
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import Deal, KpFile, Lot, Quote
from mprobot.web import auth, views
from mprobot.web import schemas as S
from mprobot.web.routes.api import _safe_path, get_session

router = APIRouter(prefix="/api/public", tags=["public"], dependencies=[Depends(auth.require_user)])

REFERENCE = Lot.raw.contains({"reference": True})  # jsonb @>: only a real boolean true counts


class PublicDealItem(S.DealListItem):
    criteria: list[S.CheckOut]


class PublicDealList(S.DealList):
    items: list[PublicDealItem]


def public_file_url(file_id: int) -> str:
    return f"/api/public/files/{file_id}"


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="не найдено")


@router.get("/deals", response_model=PublicDealList)
async def reference_deals(session: AsyncSession = Depends(get_session)) -> PublicDealList:
    stmt = (views._deal_query().where(REFERENCE)
            .order_by(Deal.met.desc().nulls_last(), Lot.published_at.desc().nulls_last(), Deal.id))
    now = datetime.now(UTC)
    items = []
    for deal, lot, title in (await session.execute(stmt)).all():
        row = views._list_item(deal, lot, title, now)
        row["margin"] = None
        items.append(PublicDealItem(**{**row, "criteria": views._checks(deal.criteria, views.CRITERIA_TITLES)}))
    return PublicDealList(items=items, total=len(items), min_fit=0)


async def _reference_deal_id(session: AsyncSession, deal_id: int) -> int:
    found = await session.scalar(views._deal_query().with_only_columns(Deal.id)
                                 .where(Deal.id == deal_id, REFERENCE))
    if found is None:
        raise _not_found()
    return found


@router.get("/deals/{deal_id}", response_model=S.DealDetail)
async def reference_deal(deal_id: int, session: AsyncSession = Depends(get_session)) -> S.DealDetail:
    detail = await views.deal_detail(session, await _reference_deal_id(session, deal_id))
    if detail is None:
        raise _not_found()
    margin = detail.margin_detail.model_copy(update={
        "cost_ex_vat": None, "discount_pct": None, "margin": None, "margin_pct": None})
    quote = detail.quote
    if quote is not None:
        quote = quote.model_copy(update={"files": [
            f.model_copy(update={"url": public_file_url(int(f.url.rsplit("/", 1)[1]))}) for f in quote.files]})
    return detail.model_copy(update={"margin": None, "margin_detail": margin, "quote": quote})


@router.get("/files/{file_id}")
async def reference_file(file_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    row = (await session.execute(
        select(KpFile, Quote.deal_id).join(Quote, Quote.id == KpFile.quote_id).where(KpFile.id == file_id))).first()
    if row is None:
        raise _not_found()
    f, deal_id = row
    await _reference_deal_id(session, deal_id)
    current = await views.current_quote(session, deal_id)
    if current is None or current.id != f.quote_id:
        raise _not_found()
    path = _safe_path(request.app.state.settings.data_dir, f.path)
    if path is None:
        raise _not_found()
    media = {"pdf": "application/pdf",
             "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}.get(f.kind)
    return FileResponse(path, media_type=media or mimetypes.guess_type(path.name)[0],
                        filename=f"KP-{f.quote_id}.{f.kind}")
