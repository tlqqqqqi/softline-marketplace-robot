"""Telegram report: the scheduled report (daily digest or cohort window) also sent to TELEGRAM_CHAT_ID, when
`notify.report.telegram` is on (and the telegram master switch, and the bot is configured).

One block in the chat: the Excel export + the КП files of the new deals (`telegram.send_with_files`, an album) with an
HTML caption: the date, the number of new deals, top lines «5/5 Title - НМЦ» while they fit the caption limit, and the
link to the deal list. "New" = not listed in an earlier Telegram report (`notifications.payload.deal_ids` of event
`telegram_report`, see `daily.new_deals`; retro excluded there). Nothing new -> nothing sent, nothing recorded.
Idempotent per window: `telegram:<chat>:report:<window>` (cohort window id, or `daily:<MSK date>`).
When: daily mode -> at or after `daily_mail_hour_msk`, skipped on a day off unless urgent; cohort modes -> once per
window, deferred in quiet hours / on a day off unless urgent (the same rules as the e-mail).
"""

from __future__ import annotations

import html
import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import async_sessionmaker

from mprobot.config import Settings
from mprobot.notify import daily, deliver, prefs, telegram
from mprobot.notify.mail import XLSX_MIME, Attachment
from mprobot.notify.stage import money, safe_url, short

logger = logging.getLogger("mprobot.notify.tg_report")

EVENT = "telegram_report"
EVENTS = (EVENT,)
LINE_TITLE = 80


def window_id(p: prefs.NotifySettings, settings: Settings, now: datetime) -> str | None:
    """The report window `now` (MSK) falls in; None when no report is due yet."""
    from mprobot.notify.cohort import current_window  # cohort imports this module

    if p.cohort.mode == "daily":
        return f"daily:{now:%Y-%m-%d}" if now.hour >= settings.daily_mail_hour_msk else None
    return current_window(p.cohort, now)


def caption(settings: Settings, now: datetime, pairs) -> str:
    """HTML caption built to fit Telegram's caption limit: values truncated before escaping, lines added while they
    fit, «и ещё N» for the rest."""
    e = html.escape
    head = [f"<b>Сводка робота за {now:%d.%m.%Y %H:%M} МСК</b>", f"Новых подходящих сделок: <b>{len(pairs)}</b>",
            "Excel и КП во вложении."]
    base = settings.public_base_url.rstrip("/")
    url = safe_url(f"{base}/deals") if base else None
    tail = [f'<a href="{e(url, quote=True)}">Список сделок</a>'] if url else []
    lines = [f"{deal.met}/5 {e(short(lot.title, LINE_TITLE))} - {e(money(lot.nmc))}" for lot, deal in pairs]
    shown: list[str] = []
    for i, line in enumerate(lines):
        rest = len(lines) - i - 1
        more = [f"и ещё {rest}"] if rest else []
        if len("\n".join([*head, "", *shown, line, *more, "", *tail])) > telegram.MAX_CAPTION:
            break
        shown.append(line)
    if len(shown) < len(lines):
        shown.append(f"и ещё {len(lines) - len(shown)}")
    return "\n".join([*head, "", *shown, "", *tail] if tail else [*head, "", *shown])


async def run(sf: async_sessionmaker, settings: Settings, p: prefs.NotifySettings, now: datetime,
              builder: daily.ExcelBuilder) -> bool:
    """Send this window's Telegram report when due; True when this call sent it."""
    if not prefs.report_telegram(p) or not telegram.enabled(settings):
        return False
    window = window_id(p, settings, now)
    if window is None:
        return False
    chat = settings.telegram_chat_id
    async with sf() as session:
        pairs = await daily.new_deals(session, settings, chat, now, p.min_fit, channel="telegram", events=EVENTS)
    if not pairs:
        return False
    urgent = any(prefs.is_urgent(lot.kp_deadline, now) for lot, _ in pairs)
    if p.cohort.mode == "daily":
        if prefs.is_day_off(p, now) and not (urgent and p.urgent_always):
            return False
    elif not prefs.may_send(p, now, urgent=urgent):
        return False
    claim = await deliver.claim(sf, channel="telegram", key=f"telegram:{chat}:report:{window}", recipient=chat,
                                event=EVENT, now=now)
    if claim.outcome != deliver.GO:
        return False
    try:
        async with sf() as session:
            excel = await builder(session, settings)
            kp, _ = await daily.kp_attachments(session, settings, pairs)
        files = [Attachment(f"sdelki-{now:%Y-%m-%d}.xlsx", excel, XLSX_MIME), *kp][: telegram.MAX_GROUP]
        message_id = await telegram.send_with_files(settings, caption(settings, now, pairs), files)
    except Exception as exc:  # noqa: BLE001 - recorded, retried on a later tick of the window
        error = str(exc) if isinstance(exc, telegram.TelegramError) else f"build failed: {type(exc).__name__}"
        await deliver.finish_failed(sf, claim, error)
        logger.warning("telegram report %s failed (attempt %s): %s", window, claim.attempt, error)
        return False
    await deliver.finish_sent(sf, claim, message_id=message_id, window=window, deal_ids=[d.id for _, d in pairs],
                              attachments=[f.filename for f in files])
    return True
