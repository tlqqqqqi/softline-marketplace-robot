"""Daily e-mail digest: one per recipient per MSK date, at or after `daily_mail_hour_msk`.

The worker calls `run_daily` every tick; the idempotency key `email:<recipient>:<MSK date>` makes every call after
the first successful one a no-op for that date. "New deals" are deals eligible now (met >= notify.min_fit, not
dismissed, deadline not passed) whose id is not in `payload.deal_ids` of any digest already sent to that recipient
(tracked on the existing notifications rows, no extra table). КП files are read only from relative paths that
resolve under DATA_DIR. The claim commits before the send (see `deliver`).
Notification settings (`prefs`): `email: false` or `report.email: false` sends nothing; on a day off the digest is
skipped before the claim (nothing recorded, its deals stay new for the next digest) unless urgent_always is on and a
new deal's КП deadline is less than 24 h away, then the whole digest goes out.
Attached: the Excel export (injectable `excel_builder(session, settings) -> bytes`) and the КП files (docx, pdf) of
the newest issued quote of each new deal built from the lot's current version (a stale or draft КП is never sent:
the deal is listed with «КП обновляется»), within ATTACH_BUDGET bytes. A deal whose КП did not go out (updating, or
over the budget) is not recorded as sent, so a later report carries it again.
Retro lots (`raw.retro`, past purchases replayed by `mprobot.retro`) never reach any e-mail: not the list, not the
КП attachments, not the workbook (the export's deal list excludes them, so does `fallback_excel`), not the test mail.
Deals already listed in a cohort mail (`notify.cohort`) count as sent for the digest too, and vice versa.
"""

from __future__ import annotations

import html as html_lib
import io
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mprobot.config import Settings
from mprobot.db.models import Deal, KpFile, Lot, Notification, Quote
from mprobot.notify import deliver, prefs
from mprobot.notify.mail import DOCX_MIME, XLSX_MIME, Attachment, MailError, mail_enabled, send_mail, transport_ready
from mprobot.notify.recipients import effective_recipients
from mprobot.notify.stage import deal_facts, deal_links, platform_label

logger = logging.getLogger("mprobot.notify.daily")

MSK = timezone(timedelta(hours=3))  # no DST since 2014; avoids a tzdata dependency in slim images
EVENT_DAILY = "daily_digest"
EVENT_COHORT = "cohort_digest"
MAIL_EVENTS = (EVENT_DAILY, EVENT_COHORT)
NOT_RETRO = func.coalesce(Lot.raw["retro"].astext, "false") != "true"
ATTACH_BUDGET = 20 * 1024 * 1024
KP_MIME = {"pdf": "application/pdf", "docx": DOCX_MIME}

ALREADY = "already"  # send_digest: sent by an earlier call
FAILED = "failed"  # send_digest: this attempt failed (recorded)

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
        select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id).where(NOT_RETRO)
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


def norm(recipient: str) -> str:
    return recipient.strip().lower()


async def included_deal_ids(session: AsyncSession, recipient: str, *, channel: str = "email",
                            events: tuple[str, ...] = MAIL_EVENTS) -> set[int]:
    """Deal ids already listed in a sent report to this recipient (`notifications.payload.deal_ids`): by default a
    digest or cohort mail. Addresses compare trimmed and lower-cased, so a re-typed address never resends old deals."""
    payloads = (await session.execute(
        select(Notification.payload).where(
            Notification.channel == channel, Notification.event.in_(events),
            func.lower(func.trim(Notification.recipient)) == norm(recipient), Notification.status == "sent",
        )
    )).scalars().all()
    return {int(i) for p in payloads for i in (p or {}).get("deal_ids", [])}


async def new_deals(session: AsyncSession, settings: Settings, recipient: str, now: datetime,
                    min_fit: int | None = None, *, channel: str = "email", events: tuple[str, ...] = MAIL_EVENTS):
    """Eligible now (met >= min_fit, default notify.min_fit; not dismissed, not retro, deadline not passed), not yet
    sent.

    No time window: a deal that commits late or qualifies after a re-score is still picked up by the next digest.
    """
    if min_fit is None:
        min_fit = (await prefs.notify_settings(session, settings)).min_fit
    seen = await included_deal_ids(session, recipient, channel=channel, events=events)
    query = (
        select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id)
        .where(Deal.met >= min_fit, Deal.status != "dismissed", NOT_RETRO,
               or_(Lot.kp_deadline.is_(None), Lot.kp_deadline > now))
        .order_by(Deal.met.desc(), Deal.priority.desc().nulls_last(), Deal.id)
    )
    if seen:
        query = query.where(Deal.id.not_in(seen))
    return (await session.execute(query)).all()


def stored_file(settings: Settings, rel: str) -> Path | None:
    """`rel` resolved under data_dir; None for an absolute path or one escaping it (`..`, symlinks)."""
    if not rel or Path(rel).is_absolute():
        return None
    root = Path(settings.data_dir).resolve()
    target = (root / rel).resolve()
    return target if target.is_relative_to(root) else None


def _safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)[:60]


KP_UPDATING = "КП обновляется"


async def kp_attachments(session: AsyncSession, settings: Settings, pairs) -> tuple[list[Attachment], list[str]]:
    out, skipped, _ = await kp_bundle(session, settings, pairs)
    return out, skipped


async def kp_bundle(session: AsyncSession, settings: Settings,
                    pairs) -> tuple[list[Attachment], list[str], set[int]]:
    """(attachments, skipped notes, ids of deals whose КП did not go out in full).

    Only the deal's newest ISSUED quote built from the lot's current version (`lot_hash == content_hash`) is
    attached; a stale, draft or superseded КП never is: the deal gets the note «КП обновляется» instead. A deal held
    back (КП updating, a file that cannot be read, or one over the size budget) should not count as delivered by a
    report."""
    out, skipped, held, used = [], [], set(), 0
    for lot, deal in pairs:
        label, number = platform_label(lot)
        quote = (await session.execute(
            select(Quote).where(Quote.deal_id == deal.id).order_by(Quote.revision.desc()).limit(1)
        )).scalar_one_or_none()
        if quote is None:
            continue
        if quote.status != "issued" or quote.lot_hash != lot.content_hash:
            skipped.append(f"{label} № {number}: {KP_UPDATING}")
            held.add(deal.id)
            continue
        rev = quote.revision
        files = (await session.execute(
            select(KpFile).where(KpFile.quote_id == quote.id).order_by(KpFile.kind)
        )).scalars().all()
        for f in files:
            name = f"KP-{re.sub(r'[^\w.-]+', '_', label)}-{_safe(number)}-r{rev}.{f.kind}"
            path = stored_file(settings, f.path)
            if path is None:
                logger.warning("kp file %s of deal %s is outside the data dir, not attached", f.id, deal.id)
                skipped.append(f"{name} (файл недоступен)")
                continue
            try:
                content = path.read_bytes()
            except OSError:  # maybe temporary: the deal stays new, its КП goes in a later report
                skipped.append(f"{name} (файл не найден)")
                held.add(deal.id)
                continue
            if used + len(content) > ATTACH_BUDGET:
                skipped.append(f"{name} (превышен размер письма)")
                held.add(deal.id)
                continue
            used += len(content)
            out.append(Attachment(name, content, KP_MIME.get(f.kind, "application/octet-stream")))
    return out, skipped, held


def render_body(settings: Settings, day, pairs, skipped: list[str]) -> str:
    """Plain-text part: one block per deal, the same facts as the Telegram message."""
    lines = [f"Сводка робота за {day:%d.%m.%Y}", ""]
    if not pairs:
        lines.append("Новых подходящих сделок нет. Полный список - во вложенном Excel.")
    else:
        lines.append(f"Новых подходящих сделок: {len(pairs)}. КП и Excel во вложении.")
        for lot, deal in pairs:
            lines += ["", *deal_text(settings, lot, deal)]
    if skipped:
        lines += ["", "Не приложены:"] + [f"- {s}" for s in skipped]
    return "\n".join(lines)


def deal_text(settings: Settings, lot, deal) -> list[str]:
    """Plain-text block of one deal (the same facts as the Telegram message)."""
    name, number = platform_label(lot)
    lines = [f"{deal.met}/5  {lot.title}", f"{name}, № {number}"]
    lines += [f"{k}: {v}" for k, v, _ in deal_facts(lot, deal)]
    lines += [f"{t}: {u}" for t, u in deal_links(lot, deal, settings)]
    return lines


def _no_link(text: str) -> str:
    """Mail apps auto-link long digit runs as phone numbers: a word joiner after every 3 digits stops that."""
    return re.sub(r"(\d{3})(?=\d)", "\\1\u2060", text)


_FONT = "font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;"


def render_html(settings: Settings, day, pairs, skipped: list[str]) -> str:
    """HTML part: inline styles and tables only (mail clients drop <style> and modern CSS)."""
    head = (f"Новых подходящих сделок: <b>{len(pairs)}</b>. КП и Excel во вложении." if pairs
            else "Новых подходящих сделок нет. Полный список - во вложенном Excel.")
    return html_page(f"Сводка робота за {day:%d.%m.%Y}", head,
                     "".join(deal_card_html(settings, lot, deal) for lot, deal in pairs), skipped)


def deal_card_html(settings: Settings, lot, deal) -> str:
    """HTML card of one deal (shared by the digest and the instant e-mail); links only with an http(s) URL."""
    e = html_lib.escape
    name, number = platform_label(lot)
    rows = "".join(
        f'<tr><td style="padding:2px 12px 2px 0;color:#667;white-space:nowrap;vertical-align:top">{e(k)}</td>'
        f'<td style="padding:2px 0">{"<b>" + e(v) + "</b>" if bold else e(v)}</td></tr>'
        for k, v, bold in deal_facts(lot, deal))
    links = " &middot; ".join(f'<a href="{e(u, quote=True)}" style="color:#9b1b30">{t}</a>'
                              for t, u in deal_links(lot, deal, settings))
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="border:1px solid #e3e5ea;border-radius:8px;margin:0 0 14px">'
            f'<tr><td style="padding:14px 16px;{_FONT}font-size:14px;color:#1d2330">'
            f'<span style="display:inline-block;background:#9b1b30;color:#fff;border-radius:4px;padding:2px 8px;'
            f'font-weight:600">{deal.met}/5</span>'
            f'<div style="font-size:16px;font-weight:600;margin:8px 0 2px">{e(lot.title)}</div>'
            f'<div style="color:#667;margin:0 0 10px">{e(name)}, № {_no_link(e(number))}</div>'
            f'<table role="presentation" cellpadding="0" cellspacing="0" style="{_FONT}font-size:14px">{rows}</table>'
            f'<div style="margin-top:10px">{links}</div></td></tr></table>')


def html_page(title: str, head_html: str, blocks_html: str, skipped: list[str]) -> str:
    """The mail's HTML frame: `title` is plain text (escaped here), `head_html` and `blocks_html` are built HTML."""
    e = html_lib.escape
    tail = ""
    if skipped:
        tail = ('<p style="color:#667">Не приложены:<br>' + "<br>".join(e(x) for x in skipped) + "</p>")
    return ('<meta name="format-detection" content="telephone=no,date=no,address=no">'
            f'<div style="{_FONT}font-size:14px;color:#1d2330;max-width:640px">'
            f'<h2 style="font-size:20px;margin:0 0 6px">{e(title)}</h2>'
            f'<p style="margin:0 0 16px">{head_html}</p>{blocks_html}{tail}'
            '<p style="color:#99a;font-size:12px;margin-top:18px">Робот маркетплейсов ПО. Получателей и расписание '
            'меняют в Настройках.</p></div>')


async def _send_one(sf: async_sessionmaker, settings: Settings, recipient: str, now: datetime,
                    builder: ExcelBuilder, p: prefs.NotifySettings) -> bool:
    if prefs.is_day_off(p, now):
        if not p.urgent_always:
            return False
        async with sf() as session:
            pending = await new_deals(session, settings, recipient, now, p.min_fit)
        if not any(prefs.is_urgent(lot.kp_deadline, now) for lot, _ in pending):
            return False
    outcome = await send_digest(sf, settings, recipient, now, builder, p, key=deliver.email_key(recipient, now.date()),
                                event=EVENT_DAILY, subject="Робот маркетплейсов ПО: сводка за {now:%d.%m.%Y}, "
                                                           "новых сделок {count}")
    return outcome == deliver.DONE


async def send_digest(sf: async_sessionmaker, settings: Settings, recipient: str, now: datetime, builder: ExcelBuilder,
                      p: prefs.NotifySettings, *, key: str, event: str, subject: str) -> str:
    """Claim `key`, send the digest (new deals, Excel, КП files), record it; `subject` formats {now} and {count}.

    Returns deliver.DONE when this call sent it, ALREADY when an earlier call did, FAILED when the build or the send
    failed (recorded, retried on a later call), else the claim outcome (deliver.BUSY / deliver.EXHAUSTED).
    """
    claim = await deliver.claim(sf, channel="email", key=key, recipient=recipient, event=event, now=now)
    if claim.outcome == deliver.DONE:
        return ALREADY
    if claim.outcome != deliver.GO:
        return claim.outcome
    try:
        async with sf() as session:
            pairs = await new_deals(session, settings, recipient, now, p.min_fit)
            excel = await builder(session, settings)
            kp, skipped, held = await kp_bundle(session, settings, pairs)
        attachments = [Attachment(f"sdelki-{now:%Y-%m-%d}.xlsx", excel, XLSX_MIME), *kp]
        text = subject.format(now=now, count=len(pairs))
        await send_mail(settings, [recipient], text, render_body(settings, now, pairs, skipped), attachments,
                        html=render_html(settings, now, pairs, skipped))
    except MailError as exc:  # operation + SMTP code only
        await deliver.finish_failed(sf, claim, str(exc))
        logger.warning("%s mail to %s failed (attempt %s): %s", event, recipient, claim.attempt, exc)
        return FAILED
    except Exception as exc:  # noqa: BLE001 - building the digest failed: recorded, retried next tick
        await deliver.finish_failed(sf, claim, f"build failed: {type(exc).__name__}")
        logger.exception("%s mail to %s: building it failed (attempt %s)", event, recipient, claim.attempt)
        return FAILED
    await deliver.finish_sent(sf, claim, until=now.isoformat(), deal_ids=[d.id for _, d in pairs if d.id not in held],
                              attachments=[a.filename for a in attachments])
    return deliver.DONE


async def run_daily(sf: async_sessionmaker, settings: Settings, now: datetime | None = None,
                    excel_builder: ExcelBuilder | None = None) -> list[str]:
    """Send today's digest to every recipient still due; returns the recipients sent to on this call.

    Recipients come from `effective_recipients` (the web app's list, else env RECIPIENT), read on every call.
    """
    if not transport_ready(settings):
        return []
    now = (now or datetime.now(UTC)).astimezone(MSK)
    if now.hour < settings.daily_mail_hour_msk:
        return []
    async with sf() as session:
        recipients = await effective_recipients(session, settings)
        p = await prefs.notify_settings(session, settings)
    if not prefs.report_email(p) or not mail_enabled(settings, recipients):
        return []
    builder = excel_builder or default_excel_builder()
    sent = []
    for recipient in recipients:
        try:
            if await _send_one(sf, settings, recipient, now, builder, p):
                sent.append(recipient)
        except Exception:  # noqa: BLE001 - one recipient never blocks the others
            logger.exception("daily mail to %s failed", recipient)
    return sent


TEST_SUBJECT = "Тест: отчёт робота по сделкам"
TEST_KP_DEALS = 3


async def latest_kp_pairs(session: AsyncSession, limit: int = TEST_KP_DEALS):
    """(lot, deal) of the `limit` deals whose КП files were rendered most recently."""
    newest = func.max(KpFile.created_at)
    ids = (await session.execute(
        select(Deal.id).join(Lot, Lot.id == Deal.lot_id).join(Quote, Quote.deal_id == Deal.id)
        .join(KpFile, KpFile.quote_id == Quote.id).where(NOT_RETRO)
        .group_by(Deal.id).order_by(newest.desc(), Deal.id.desc()).limit(limit)
    )).scalars().all()
    if not ids:
        return []
    rows = (await session.execute(select(Lot, Deal).join(Deal, Deal.lot_id == Lot.id).where(Deal.id.in_(ids)))).all()
    order = {d: i for i, d in enumerate(ids)}
    return sorted(rows, key=lambda r: order[r[1].id])


def render_test_body(settings: Settings, pairs, skipped: list[str]) -> str:
    lines = [
        "Это тестовое письмо робота маркетплейсов ПО: почта настроена, адрес получателя верный.",
        "",
        f"Ежедневный отчёт приходит в {settings.daily_mail_hour_msk:02d}:00 МСК: список новых подходящих сделок, "
        "Excel-выгрузка всех сделок и файлы КП (docx, pdf) по новым сделкам.",
        "",
        "К этому письму для примера приложены текущая Excel-выгрузка"
        + (f" и КП последних сделок ({len(pairs)})." if pairs else "; готовых КП пока нет."),
    ]
    for lot, _deal in pairs:
        lines.append(f"- {lot.title} ({lot.platform}, № {lot.external_id})")
    if skipped:
        lines += ["", "Не приложены:"] + [f"- {s}" for s in skipped]
    return "\n".join(lines)


async def send_test_mail(session: AsyncSession, settings: Settings, recipients: list[str], excel: bytes,
                         now: datetime | None = None) -> None:
    """One message to all `recipients` right now. Writes no notification row: the real digest is unaffected.

    Raises MailError (operation + SMTP code only) when the send fails.
    """
    now = (now or datetime.now(UTC)).astimezone(MSK)
    pairs = await latest_kp_pairs(session)
    kp, skipped = await kp_attachments(session, settings, pairs)
    attachments = [Attachment(f"sdelki-{now:%Y-%m-%d}.xlsx", excel, XLSX_MIME), *kp]
    await send_mail(settings, recipients, TEST_SUBJECT, render_test_body(settings, pairs, skipped), attachments)
