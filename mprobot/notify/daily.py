"""Daily e-mail digest: one per recipient per MSK date, at or after `daily_mail_hour_msk`.

The worker calls `run_daily` every tick; the idempotency key `email:<recipient>:<MSK date>` makes every call after
the first successful one a no-op for that date. "New deals" are deals with met >= fit_threshold created in the window
since the previous sent digest to the same recipient (its payload `until`), or the last 24 h for the first one.
Attached: the Excel export (injectable `excel_builder(session, settings) -> bytes`) and the КП files (docx, pdf) of
the latest quote revision of each new deal, within ATTACH_BUDGET bytes.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.config import Settings
from mprobot.db.models import Deal, KpFile, Lot, Notification, Quote
from mprobot.notify import deliver
from mprobot.notify.mail import DOCX_MIME, XLSX_MIME, Attachment, mail_enabled, send_mail
from mprobot.notify.stage import deal_url, money

logger = logging.getLogger("mprobot.notify.daily")

MSK = timezone(timedelta(hours=3))  # no DST since 2014; avoids a tzdata dependency in slim images
EVENT_DAILY = "daily_digest"
ATTACH_BUDGET = 20 * 1024 * 1024
KP_MIME = {"pdf": "application/pdf", "docx": DOCX_MIME}

ExcelBuilder = Callable[[AsyncSession, Settings], Awaitable[bytes]]


async def fallback_excel(session: AsyncSession, settings: Settings) -> bytes:
    """Minimal deals sheet, used only until the API lane's export is importable."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Сделки"
    ws.append(["Площадка", "Номер", "Наименование", "Заказчик", "НМЦ", "Соответствие", "Маржа (оценка)",
               "Срок подачи КП (МСК)", "Ссылка"])
    rows = (await session.execute(
        select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id)
        .order_by(Deal.met.desc().nulls_last(), Deal.priority.desc().nulls_last(), Deal.id)
    )).all()
    for lot, deal in rows:
        ws.append([lot.platform, lot.external_id, lot.title, lot.customer_name,
                   float(lot.nmc) if lot.nmc is not None else None,
                   f"{deal.met}/5" if deal.met is not None else None,
                   float(deal.margin) if deal.margin is not None else None,
                   lot.kp_deadline.astimezone(MSK).strftime("%d.%m.%Y %H:%M") if lot.kp_deadline else None,
                   lot.url])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def default_excel_builder() -> ExcelBuilder:
    """The API lane's workbook (`mprobot.web.export:build_workbook`) when present, else `fallback_excel`."""
    try:
        from mprobot.web.export import build_workbook  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:
        if exc.name not in ("mprobot.web.export",):
            raise
        return fallback_excel

    async def _lane_export(session: AsyncSession, settings: Settings) -> bytes:
        return await build_workbook(session, settings.fit_threshold, settings.public_base_url)

    return _lane_export


async def _window_start(session: AsyncSession, recipient: str, now: datetime) -> datetime:
    last = (await session.execute(
        select(Notification.payload).where(
            Notification.channel == "email", Notification.event == EVENT_DAILY,
            Notification.recipient == recipient, Notification.status == "sent",
        ).order_by(Notification.sent_at.desc()).limit(1)
    )).scalar_one_or_none()
    if last and last.get("until"):
        return datetime.fromisoformat(last["until"])
    return now - timedelta(hours=24)


async def new_deals(session: AsyncSession, settings: Settings, since: datetime, until: datetime):
    return (await session.execute(
        select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id)
        .where(Deal.created_at > since, Deal.created_at <= until, Deal.met >= settings.fit_threshold,
               Deal.status != "dismissed")
        .order_by(Deal.met.desc(), Deal.priority.desc().nulls_last(), Deal.id)
    )).all()


def _safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)[:60]


async def kp_attachments(session: AsyncSession, settings: Settings, pairs) -> tuple[list[Attachment], list[str]]:
    out, skipped, used = [], [], 0
    for lot, deal in pairs:
        rev = (await session.execute(
            select(func.max(Quote.revision)).where(Quote.deal_id == deal.id))).scalar_one_or_none()
        if rev is None:
            continue
        files = (await session.execute(
            select(KpFile).join(Quote, Quote.id == KpFile.quote_id)
            .where(Quote.deal_id == deal.id, Quote.revision == rev).order_by(KpFile.kind)
        )).scalars().all()
        for f in files:
            name = f"KP-{_safe(lot.platform)}-{_safe(lot.external_id)}-r{rev}.{f.kind}"
            path = settings.data_dir / f.path
            try:
                content = path.read_bytes()
            except OSError:
                skipped.append(f"{name} (файл не найден)")
                continue
            if used + len(content) > ATTACH_BUDGET:
                skipped.append(f"{name} (превышен размер письма)")
                continue
            used += len(content)
            out.append(Attachment(name, content, KP_MIME.get(f.kind, "application/octet-stream")))
    return out, skipped


def render_body(settings: Settings, day, pairs, skipped: list[str]) -> str:
    lines = [f"Сводка робота за {day:%d.%m.%Y}.", ""]
    if not pairs:
        lines.append("Новых подходящих сделок нет. Полный список - во вложенном Excel.")
    else:
        lines.append(f"Новых подходящих сделок: {len(pairs)}.")
        for lot, deal in pairs:
            lines.append("")
            lines.append(f"- {deal.met}/5 {lot.title} ({lot.platform}, № {lot.external_id})")
            lines.append(f"  НМЦ: {money(lot.nmc)}; маржа (оценка): {money(deal.margin)}")
            url = deal_url(settings, deal.id)
            lines.append(f"  {url or lot.url}")
    if skipped:
        lines += ["", "Не приложены:"] + [f"- {s}" for s in skipped]
    return "\n".join(lines)


async def _send_one(sf: async_sessionmaker, settings: Settings, recipient: str, now: datetime,
                    builder: ExcelBuilder) -> bool:
    async with sf() as session, session.begin():
        row = await deliver.claim(session, channel="email", key=deliver.email_key(recipient, now.date()),
                                  recipient=recipient, event=EVENT_DAILY)
        if row is None:
            return False
        try:
            since = await _window_start(session, recipient, now)
            pairs = await new_deals(session, settings, since, now)
            excel = await builder(session, settings)
            kp, skipped = await kp_attachments(session, settings, pairs)
            attachments = [Attachment(f"sdelki-{now:%Y-%m-%d}.xlsx", excel, XLSX_MIME), *kp]
            subject = f"Робот маркетплейсов ПО: сводка за {now:%d.%m.%Y}, новых сделок {len(pairs)}"
            await send_mail(settings, [recipient], subject, render_body(settings, now, pairs, skipped), attachments)
        except Exception as exc:  # noqa: BLE001 - recorded on the row, retried next tick
            deliver.mark_failed(row, exc)
            logger.warning("daily mail to %s failed (attempt %s): %s", recipient, row.attempts, exc)
            return False
        deliver.mark_sent(row, until=now.isoformat(), deal_ids=[d.id for _, d in pairs],
                          attachments=[a.filename for a in attachments])
        return True


async def run_daily(sf: async_sessionmaker, settings: Settings, now: datetime | None = None,
                    excel_builder: ExcelBuilder | None = None) -> list[str]:
    """Send today's digest to every recipient still due; returns the recipients sent to on this call."""
    if not mail_enabled(settings):
        return []
    now = (now or datetime.now(UTC)).astimezone(MSK)
    if now.hour < settings.daily_mail_hour_msk:
        return []
    builder = excel_builder or default_excel_builder()
    sent = []
    for recipient in settings.mail_recipients:
        try:
            if await _send_one(sf, settings, recipient, now, builder):
                sent.append(recipient)
        except Exception:  # noqa: BLE001 - one recipient never blocks the others
            logger.exception("daily mail to %s failed", recipient)
    return sent
