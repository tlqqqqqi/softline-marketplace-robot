"""JSON API routes. Everything except /api/health and /api/login needs the session cookie."""

from __future__ import annotations

import hmac
import logging
import mimetypes
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.core import docs_read, exclusion
from mprobot.core.locks import lock_lot_chain
from mprobot.db.models import Deal, KpFile, Lot, Quote, QuoteLine, User
from mprobot.kp.quote import QuoteConflict, QuoteError
from mprobot.notify import daily, mail, recipients
from mprobot.web import auth, docs_views, export, runtime_settings, views
from mprobot.web import schemas as S

logger = logging.getLogger("mprobot.web.api")


class QuoteReviser(Protocol):
    """Lane 14 (`mprobot.kp.quote.revise_line_price`): new revision of `quote_id` with one manager edit on
    quote line `line_id`: the price (ex VAT), and `qty` / `vat` (a fraction) when given (passed only then);
    None = unchanged. Supersedes the old one, marks the КП files for rebuild; returns the new quote id. Runs
    inside the caller's transaction (no commit)."""

    async def __call__(self, session: AsyncSession, quote_id: int, line_id: int, unit_price: Decimal | None, *,
                      by: str, qty: Decimal | None = None, vat: Decimal | None = None) -> int: ...


async def default_reviser(session, quote_id, line_id, unit_price, *, by, qty=None, vat=None):
    try:
        from mprobot.kp.quote import revise_line_price  # lane 14, imported lazily
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="модуль КП ещё не подключён") from exc
    return await revise_line_price(session, quote_id, line_id, unit_price, by=by, qty=qty, vat=vat)


async def get_session(request: Request):
    async with request.app.state.session_factory() as session:
        yield session


public = APIRouter(prefix="/api")
private = APIRouter(prefix="/api", dependencies=[Depends(auth.require_user)])


def _same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(), expected.encode())


@public.post("/login", response_model=S.LoginOut)
async def login(body: S.LoginIn, request: Request, response: Response,
                session: AsyncSession = Depends(get_session)) -> S.LoginOut:
    settings = request.app.state.settings
    env_login, env_password = auth.env_credentials(settings)
    if not env_login or not env_password:
        raise HTTPException(status_code=503, detail="вход не настроен")
    if not (_same(body.login, env_login) & _same(body.password, env_password)):  # no write before this
        raise HTTPException(status_code=401, detail="неверный логин или пароль")
    user = await session.scalar(select(User).where(User.login == env_login))
    if user is None or not auth.verify_password(env_password, user.password_hash):  # first login or rotated
        password_hash = auth.hash_password(env_password)
        await session.execute(pg_insert(User).values(login=env_login, password_hash=password_hash)
                              .on_conflict_do_update(index_elements=[User.login],
                                                     set_={"password_hash": password_hash}))
        await session.commit()
    secret = auth.session_secret(settings)
    token = auth.make_token(secret, env_login, auth.credential_version(secret, env_login, env_password))
    response.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_SECONDS, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return S.LoginOut(login=env_login)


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
                fit: str | None = Query(None, pattern=r"^[0-5](,[0-5])*$"),
                q: str | None = None, session: AsyncSession = Depends(get_session)) -> S.DealList:
    if min_fit is None:
        min_fit = await _threshold(session, request)
    exact = sorted({int(x) for x in fit.split(",")}) if fit else None
    return await views.list_deals(session, min_fit, platform, q, fit=exact)


@private.get("/deals/{deal_id}", response_model=S.DealDetail)
async def deal(deal_id: int, session: AsyncSession = Depends(get_session)) -> S.DealDetail:
    detail = await views.deal_detail(session, deal_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    return detail


async def _lock_base_quote(session: AsyncSession, deal_id: int, base_revision: int | None) -> tuple[Deal, Quote]:
    """Locks Lot -> Deal -> Quote (the order every КП writer and the collector use), then picks the revision
    the edit is based on: `base_revision`, or the latest when None. A base that is no longer the latest is
    passed on as is; the reviser refuses it with QuoteConflict (409)."""
    chain = await lock_lot_chain(session, deal_id=deal_id)
    if chain is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    deal_row = next(d for d in chain.deals if d.id == deal_id)
    if base_revision is None:
        quote = await views.current_quote(session, deal_id)
    else:
        quote = await session.scalar(select(Quote).where(Quote.deal_id == deal_id, Quote.revision == base_revision))
    if quote is None:
        raise HTTPException(status_code=404, detail="у сделки нет КП" if base_revision is None
                            else f"нет ревизии КП {base_revision}")
    return deal_row, quote


async def _revise(request: Request, session: AsyncSession, quote_id: int, line_id: int, edit: S.LinePriceEdit
                  | S.PriceEditLine, user: str) -> int:
    extra = {k: v for k, v in (("qty", edit.qty), ("vat", edit.vat)) if v is not None}
    try:
        return await request.app.state.quote_reviser(session, quote_id, line_id, edit.unit_price, by=user, **extra)
    except QuoteConflict as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except QuoteError as exc:
        await session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None


async def _line_ids(session: AsyncSession, quote_id: int) -> dict[int, int]:
    rows = await session.execute(select(QuoteLine.position, QuoteLine.id).where(QuoteLine.quote_id == quote_id))
    return dict(rows.all())


async def _finish(session: AsyncSession, deal_row: Deal, quote_id: int) -> S.QuoteOut:
    deal_row.kp_status = "pending"
    await session.commit()  # the only commit of an edit
    quote = await session.get(Quote, quote_id)
    await session.refresh(quote)
    return await views.quote_out(session, quote)


@private.patch("/deals/{deal_id}/lines/{line_id}", response_model=S.QuoteOut)
async def edit_line(deal_id: int, line_id: int, body: S.LinePriceEdit, request: Request,
                    user: str = Depends(auth.require_user),
                    session: AsyncSession = Depends(get_session)) -> S.QuoteOut:
    deal_row, quote = await _lock_base_quote(session, deal_id, body.base_revision)
    if line_id not in (await _line_ids(session, quote.id)).values():
        raise HTTPException(status_code=404, detail="строка КП не найдена")
    new_id = await _revise(request, session, quote.id, line_id, body, user)
    return await _finish(session, deal_row, new_id)


@private.patch("/deals/{deal_id}/prices", response_model=S.QuoteOut)
async def edit_prices(deal_id: int, body: S.PriceEdit, request: Request, user: str = Depends(auth.require_user),
                      session: AsyncSession = Depends(get_session)) -> S.QuoteOut:
    """Several lines by position, all or nothing: every position is checked before the first write, then one
    revision per line, each on top of the previous one, and a single commit."""
    if not body.lines:
        raise HTTPException(status_code=422, detail="нет строк")
    deal_row, quote = await _lock_base_quote(session, deal_id, body.base_revision)
    lines = await _line_ids(session, quote.id)
    missing = sorted({e.position for e in body.lines} - lines.keys())
    if missing:
        raise HTTPException(status_code=404, detail=f"нет строк: {', '.join(map(str, missing))}")
    quote_id = quote.id
    for edit in body.lines:
        line_id = lines.get(edit.position)
        if line_id is None:  # the reviser dropped a line: nothing is committed
            raise HTTPException(status_code=409, detail=f"строка {edit.position} пропала из ревизии")
        quote_id = await _revise(request, session, quote_id, line_id, edit, user)
        lines = await _line_ids(session, quote_id)
    return await _finish(session, deal_row, quote_id)


@private.post("/deals/{deal_id}/kp", response_model=S.KpRequestOut, status_code=202)
async def request_kp(deal_id: int, session: AsyncSession = Depends(get_session)) -> S.KpRequestOut:
    chain = await lock_lot_chain(session, deal_id=deal_id)  # the order every КП writer takes
    if chain is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    deal_row = next(d for d in chain.deals if d.id == deal_id)
    deal_row.kp_status = "pending"  # the worker's pending-КП job picks it up
    deal_row.updated_at = datetime.now(UTC)  # a new request identity (the job rechecks it)
    await session.commit()
    return S.KpRequestOut(deal_id=deal_id, kp_status="pending")


@private.post("/deals/{deal_id}/kp/draft", response_model=S.KpDraftOut, status_code=201)
async def create_kp_draft(deal_id: int, request: Request, user: str = Depends(auth.require_user),
                          session: AsyncSession = Depends(get_session)) -> S.KpDraftOut:
    """A manager draft right now (whatever is missing), so the «Данные для КП» dialog has lines to fill in."""
    from mprobot.kp.quote import QuoteError, create_quote

    chain = await lock_lot_chain(session, deal_id=deal_id)
    if chain is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    # a quote for the current lot version already exists (draft or issued, e.g. from another tab): reuse it, never
    # supersede it with a fresh catalog draft
    current = await session.scalar(
        select(Quote).where(Quote.deal_id == deal_id, Quote.status.in_(("draft", "issued")),
                            Quote.lot_hash == chain.lot.content_hash).order_by(Quote.revision.desc()).limit(1))
    if current is not None:
        return S.KpDraftOut(deal_id=deal_id, revision=current.revision)
    deal_row = next(d for d in chain.deals if d.id == deal_id)
    status_before = deal_row.kp_status
    try:
        quote = await create_quote(session, deal_id, request.app.state.settings, source="manager", created_by=user)
    except QuoteError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    deal_row.kp_status = status_before  # opening the dialog builds nothing: its submit queues the build
    await session.commit()
    return S.KpDraftOut(deal_id=deal_id, revision=quote.revision)


async def _deal_lot(session: AsyncSession, deal_id: int) -> Lot:
    lot = await session.scalar(select(Lot).join(Deal, Deal.lot_id == Lot.id).where(Deal.id == deal_id))
    if lot is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    return lot


@private.get("/deals/{deal_id}/read-docs", response_model=S.DocsReadOut)
async def docs_read_status(deal_id: int, session: AsyncSession = Depends(get_session)) -> S.DocsReadOut:
    return await docs_views.docs_read_out(session, await _deal_lot(session, deal_id))


@private.post("/deals/{deal_id}/read-docs", response_model=S.DocsReadOut, status_code=202)
async def request_docs_read(deal_id: int, user: str = Depends(auth.require_user),
                            session: AsyncSession = Depends(get_session)) -> S.DocsReadOut:
    """Queue a read of the lot's documents regardless of the promising-lot gate; the worker reads it and the
    lot is scored again. Idempotent while a read is queued or running."""
    await _deal_lot(session, deal_id)
    await docs_read.set_lock_timeout(session)
    try:
        chain = await lock_lot_chain(session, deal_id=deal_id)  # the worker may hold the lot during a read
    except DBAPIError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="лот сейчас обрабатывается, повторите через минуту") from None
    if chain is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    if not chain.lot.docs:
        raise HTTPException(status_code=422, detail="у лота нет документов")
    try:
        await docs_read.request_read(session, chain.lot, by=user)
    except docs_read.ReadRefused as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    await session.commit()
    return await docs_views.docs_read_out(session, chain.lot)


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
async def excluded(category: S.ExclusionCategory | None = None,
                   session: AsyncSession = Depends(get_session)) -> S.ExcludedList:
    return await views.excluded(session, category)


@private.post("/lots/{lot_id}/restore", response_model=S.RestoreOut)
async def restore_lot(lot_id: int, user: str = Depends(auth.require_user),
                      session: AsyncSession = Depends(get_session)) -> S.RestoreOut:
    """«Вернуть в сделки»: the excluded lot goes back to the pipeline with its failed hard checks waived
    (`exclusion.restore_lot`). A repeat on a restored lot answers restored=False; a lot that was never excluded
    and restored is a 409."""
    await docs_read.set_lock_timeout(session)
    try:
        chain = await lock_lot_chain(session, lot_id=lot_id)  # the worker may hold the lot in a stage
    except DBAPIError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="лот сейчас обрабатывается, повторите через минуту") from None
    if chain is None:
        raise HTTPException(status_code=404, detail="лот не найден")
    lot = chain.lot
    restored = await exclusion.restore_lot(session, lot, by=user)
    if not restored and exclusion.RESTORE_KEY not in (lot.raw or {}):
        raise HTTPException(status_code=409, detail="лот не исключён")
    await session.commit()
    return S.RestoreOut(lot_id=lot.id, stage=lot.stage, deal_id=chain.deals[0].id if chain.deals else None,
                        restored=restored)


@private.post("/deals/{deal_id}/dismiss", response_model=S.DismissOut)
async def dismiss_deal(deal_id: int, body: S.DismissIn, user: str = Depends(auth.require_user),
                       session: AsyncSession = Depends(get_session)) -> S.DismissOut:
    """«Убрать в архив»: the deal's lot goes to the archive under «Убрано вручную» with the reason, who and when
    (`exclusion.dismiss_lot`); «Вернуть в сделки» (restore) undoes it. A repeat answers dismissed=False."""
    await docs_read.set_lock_timeout(session)
    try:
        chain = await lock_lot_chain(session, deal_id=deal_id)  # the worker may hold the lot in a stage
    except DBAPIError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="лот сейчас обрабатывается, повторите через минуту") from None
    if chain is None:
        raise HTTPException(status_code=404, detail="сделка не найдена")
    dismissed = await exclusion.dismiss_lot(session, chain.lot, by=user, reason=body.reason, note=body.note)
    await session.commit()
    return S.DismissOut(lot_id=chain.lot.id, deal_id=deal_id, dismissed=dismissed)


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


MAIL_TEST_INTERVAL = 30.0  # seconds between two test e-mails (per app process)


@private.get("/telegram/bot", response_model=S.TelegramBotOut)
async def telegram_bot(request: Request) -> S.TelegramBotOut:
    """Which bot to add to the group: its @username (getMe, cached)."""
    from mprobot.notify import telegram

    return S.TelegramBotOut(username=await telegram.bot_username(request.app.state.settings))


@private.post("/telegram/test", response_model=S.TelegramTestOut)
async def telegram_test(request: Request, session: AsyncSession = Depends(get_session)) -> S.TelegramTestOut:
    """Send one test message to the effective chat (the id saved in Settings, else env TELEGRAM_CHAT_ID)."""
    from mprobot.notify import prefs, telegram

    settings = await prefs.with_chat(session, request.app.state.settings)
    if not settings.telegram_bot_token.get_secret_value():
        raise HTTPException(status_code=400, detail="Telegram не настроен: на сервере нет токена бота")
    if not settings.telegram_chat_id:
        raise HTTPException(status_code=400, detail="Не задан ID чата Telegram")
    now = time.monotonic()
    last = getattr(request.app.state, "tg_test_at", None)
    if last is not None and now - last < MAIL_TEST_INTERVAL:
        raise HTTPException(status_code=429, detail="Тестовое сообщение можно отправлять не чаще раза в 30 секунд")
    request.app.state.tg_test_at = now
    try:
        text = "<b>Робот маркетплейсов ПО</b>\nТестовое сообщение: бот пишет в этот чат."
        await telegram.send_message(settings, text, html=True)
    except telegram.TelegramError as exc:
        logger.warning("telegram test failed: %s", exc)
        raise HTTPException(status_code=502, detail="Telegram не принял сообщение: проверьте ID чата и что бот "
                                                    "добавлен в чат") from None
    return S.TelegramTestOut(chat_id=settings.telegram_chat_id)


@private.post("/mail/test", response_model=S.MailTestOut)
async def mail_test(request: Request, session: AsyncSession = Depends(get_session)) -> S.MailTestOut:
    """Send one test e-mail now to the effective recipients (Excel + КП of up to 3 latest deals). No digest row."""
    settings = request.app.state.settings
    if not mail.transport_ready(settings):
        raise HTTPException(status_code=400, detail="Почта не настроена: нет ключа SMTP или адреса отправителя")
    to = await recipients.effective_recipients(session, settings)
    if not to:
        raise HTTPException(status_code=400, detail="Не заданы получатели отчёта")
    now = time.monotonic()
    last = getattr(request.app.state, "mail_test_at", None)
    if last is not None and now - last < MAIL_TEST_INTERVAL:
        raise HTTPException(status_code=429, detail="Тестовое письмо можно отправлять не чаще раза в 30 секунд")
    request.app.state.mail_test_at = now
    base = settings.public_base_url or str(request.base_url)
    excel = await export.build_workbook(session, await _threshold(session, request), base)
    try:
        await daily.send_test_mail(session, settings, to, excel)
    except mail.MailError as exc:
        logger.warning("test mail failed: %s", exc)  # operation + SMTP code only
        raise HTTPException(status_code=502, detail="Не удалось отправить письмо: почтовый сервер отклонил отправку"
                            " или недоступен") from None
    return S.MailTestOut(sent_to=to)


@private.get("/export.xlsx")
async def export_xlsx(request: Request, fit: str | None = None, sheets: str | None = None, ids: str | None = None,
                      session: AsyncSession = Depends(get_session)) -> Response:
    """Optional choices: fit=5,4 (exact scores), sheets=top,all,excluded,platforms, ids=1,2 (deal ids)."""

    def parts(raw: str | None) -> list[str] | None:
        return None if raw is None else [p.strip() for p in raw.split(",") if p.strip()]

    def numbers(raw: str | None, ok) -> set[int] | None:
        if raw is None:
            return None
        values = {int(x) for x in parts(raw)}  # ValueError on a non-integer
        if not values or not all(ok(v) for v in values):
            raise ValueError(raw)
        return values

    try:
        fit_set = numbers(fit, lambda v: 0 <= v <= 5)
        id_set = numbers(ids, lambda v: v > 0)
    except ValueError:
        raise HTTPException(status_code=422, detail="fit: оценки 0..5, ids: номера сделок > 0, через запятую") from None
    sheet_set = None if sheets is None else set(parts(sheets))
    if sheet_set is not None and (not sheet_set or not sheet_set <= set(export.SHEETS)):
        raise HTTPException(status_code=422, detail="sheets: top, all, excluded, platforms")
    settings = request.app.state.settings
    base = settings.public_base_url or str(request.base_url)
    data = await export.build_workbook(session, await _threshold(session, request), base, fit=fit_set,
                                       sheets=sheet_set, ids=id_set)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="mprobot-deals.xlsx"'})
