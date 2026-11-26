"""JSON API routes. Everything except /api/health and /api/login needs the session cookie."""

from __future__ import annotations

import mimetypes
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.db.models import Deal, KpFile, Quote, QuoteLine, User
from mprobot.web import auth, export, runtime_settings, views
from mprobot.web import schemas as S


class QuoteReviser(Protocol):
    """Lane 14 (`mprobot.kp.quote.revise_line_price`): new revision of `quote_id` with one manager price
    (ex VAT) on quote line `line_id`; supersedes the old one, marks the КП files for rebuild; returns the new
    quote id. Runs inside the caller's transaction (no commit)."""

    async def __call__(self, session: AsyncSession, quote_id: int, line_id: int, unit_price: Decimal, *,
                      by: str) -> int: ...


async def default_reviser(session, quote_id, line_id, unit_price, *, by):
    try:
        from mprobot.kp.quote import revise_line_price  # lane 14, imported lazily
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="модуль КП ещё не подключён") from exc
    return await revise_line_price(session, quote_id, line_id, unit_price, by=by)


async def get_session(request: Request):
    async with request.app.state.session_factory() as session:
        yield session


public = APIRouter(prefix="/api")
private = APIRouter(prefix="/api", dependencies=[Depends(auth.require_user)])


@public.post("/login", response_model=S.LoginOut)
async def login(body: S.LoginIn, request: Request, response: Response,
                session: AsyncSession = Depends(get_session)) -> S.LoginOut:
    settings = request.app.state.settings
    env_login, env_password = auth.env_credentials(settings)
    if not env_login or not env_password:
        raise HTTPException(status_code=503, detail="вход не настроен")
    user = await session.scalar(select(User).where(User.login == env_login))
    if user is None:
        user = User(login=env_login, password_hash=auth.hash_password(env_password))
        session.add(user)
        await session.commit()
    elif not auth.verify_password(env_password, user.password_hash):  # env password rotated
        user.password_hash = auth.hash_password(env_password)
        await session.commit()
    if body.login != user.login or not auth.verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="неверный логин или пароль")
    response.set_cookie(auth.COOKIE, auth.make_token(auth.session_secret(settings), user.login),
                        max_age=auth.SESSION_SECONDS, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return S.LoginOut(login=user.login)


@private.get("/me", response_model=S.LoginOut)
async def me(user: str = Depends(auth.require_user)) -> S.LoginOut:
    return S.LoginOut(login=user)


@private.post("/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(auth.COOKIE)
    return {"ok": True}


async def _threshold(session, request) -> int:
    return (await runtime_settings.load(session, request.app.state.settings)).fit_threshold


@private.get("/deals", response_model=S.DealList)
async def deals(request: Request, min_fit: int | None = Query(None, ge=0, le=5), platform: str | None = None,
                q: str | None = None, session: AsyncSession = Depends(get_session)) -> S.DealList:
    if min_fit is None:
        min_fit = await _threshold(session, request)
    return await views.list_deals(session, min_fit, platform, q)


@private.get("/deals/{deal_id}", response_model=S.DealDetail)
async def deal(deal_id: int, session: AsyncSession = Depends(get_session)) -> S.DealDetail:
    detail = await views.deal_detail(session, deal_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    return detail


async def _revise(request, session, deal_id: int, line_id: int, price: Decimal, by: str) -> S.QuoteOut:
    quote = await views.current_quote(session, deal_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="у сделки нет КП")
    line = await session.get(QuoteLine, line_id)
    if line is None or line.quote_id != quote.id:
        raise HTTPException(status_code=404, detail="строка КП не найдена")
    new_id = await request.app.state.quote_reviser(session, quote.id, line_id, price, by=by)
    quote = await session.get(Quote, new_id)
    deal_row = await session.get(Deal, deal_id)
    deal_row.kp_status = "pending"
    await session.commit()
    await session.refresh(quote)
    return await views.quote_out(session, quote)


@private.patch("/deals/{deal_id}/lines/{line_id}", response_model=S.QuoteOut)
async def edit_line(deal_id: int, line_id: int, body: S.LinePriceEdit, request: Request,
                    user: str = Depends(auth.require_user),
                    session: AsyncSession = Depends(get_session)) -> S.QuoteOut:
    return await _revise(request, session, deal_id, line_id, body.unit_price, user)


@private.patch("/deals/{deal_id}/prices", response_model=S.QuoteOut)
async def edit_prices(deal_id: int, body: S.PriceEdit, request: Request, user: str = Depends(auth.require_user),
                      session: AsyncSession = Depends(get_session)) -> S.QuoteOut:
    """Several lines by position: one revision per line, each on top of the previous one."""
    quote = None
    for edit in body.lines:
        current = await views.current_quote(session, deal_id)
        if current is None:
            raise HTTPException(status_code=404, detail="у сделки нет КП")
        line_id = await session.scalar(select(QuoteLine.id).where(
            QuoteLine.quote_id == current.id, QuoteLine.position == edit.position))
        if line_id is None:
            raise HTTPException(status_code=404, detail=f"нет строки {edit.position}")
        quote = await _revise(request, session, deal_id, line_id, edit.unit_price, user)
    if quote is None:
        raise HTTPException(status_code=422, detail="нет строк")
    return quote


@private.post("/deals/{deal_id}/kp", response_model=S.KpRequestOut, status_code=202)
async def request_kp(deal_id: int, session: AsyncSession = Depends(get_session)) -> S.KpRequestOut:
    deal_row = await session.get(Deal, deal_id)
    if deal_row is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    deal_row.kp_status = "pending"  # the worker's kp stage picks pending deals up
    await session.commit()
    return S.KpRequestOut(deal_id=deal_id, kp_status="pending")


def _safe_path(data_dir, rel: str) -> Path | None:
    """The stored path, only when it stays inside data_dir and exists."""
    root = Path(data_dir).resolve()
    path = (root / rel).resolve()
    return path if path.is_relative_to(root) and path.is_file() else None


@private.get("/files/{file_id}")
async def download(file_id: int, request: Request, session: AsyncSession = Depends(get_session)):
    f = await session.get(KpFile, file_id)
    if f is None:
        raise HTTPException(status_code=404, detail="файл не найден")
    path = _safe_path(request.app.state.settings.data_dir, f.path)
    if path is None:
        raise HTTPException(status_code=404, detail="файл не найден")
    media = {"pdf": "application/pdf",
             "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}.get(f.kind)
    return FileResponse(path, media_type=media or mimetypes.guess_type(path.name)[0],
                        filename=f"KP-{f.quote_id}.{f.kind}")


@private.get("/excluded", response_model=S.ExcludedList)
async def excluded(session: AsyncSession = Depends(get_session)) -> S.ExcludedList:
    return await views.excluded(session)


@private.get("/stats", response_model=S.Stats)
async def stats(request: Request, session: AsyncSession = Depends(get_session)) -> S.Stats:
    return await views.stats(session, await _threshold(session, request))


@private.get("/platforms", response_model=list[S.PlatformOut])
async def platforms(session: AsyncSession = Depends(get_session)) -> list[S.PlatformOut]:
    return await views.platforms(session)


@private.get("/settings", response_model=S.SettingsOut)
async def get_settings(request: Request, session: AsyncSession = Depends(get_session)) -> S.SettingsOut:
    return await runtime_settings.load(session, request.app.state.settings)


@private.put("/settings", response_model=S.SettingsOut)
async def put_settings(body: S.SettingsIn, request: Request,
                       session: AsyncSession = Depends(get_session)) -> S.SettingsOut:
    await runtime_settings.save(session, body)
    await session.commit()
    return await runtime_settings.load(session, request.app.state.settings)


@private.get("/export.xlsx")
async def export_xlsx(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    settings = request.app.state.settings
    base = settings.public_base_url or str(request.base_url)
    data = await export.build_workbook(session, await _threshold(session, request), base)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="mprobot-deals.xlsx"'})
