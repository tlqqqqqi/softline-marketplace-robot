"""Telegram report: the scheduled report (daily digest or cohort window) also sent to TELEGRAM_CHAT_ID, when
`notify.report.telegram` is on (and the telegram master switch, and the bot is configured).

One block in the chat: the Excel export + the КП files of the new deals (`telegram.send_with_files`, albums of up to
10 files; more files -> several albums, each recorded in the claim payload so a retry resends only the rest) with an
HTML caption on the last album: the date, the number of new deals, top lines «5/5 Title - НМЦ» while they fit the
caption limit, the files not attached, and the link to the deal list. "New" = not listed in an earlier Telegram
report (`notifications.payload.deal_ids` of event `telegram_report`, see `daily.new_deals`; retro excluded there); a
deal whose КП did not go out (updating, over the size budget) is not recorded, so a later report carries it.
Nothing new -> nothing sent, nothing recorded.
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
SENT_FILES, FIRST_ID = "sent_files", "first_message_id"  # claim payload: progress of a multi-album report
LINE_TITLE = 80


def window_id(p: prefs.NotifySettings, settings: Settings, now: datetime) -> str | None:
    """The report window `now` (MSK) falls in; None when no report is due yet."""
    from mprobot.notify.cohort import current_window  # cohort imports this module

    if p.cohort.mode == "daily":
        return f"daily:{now:%Y-%m-%d}" if now.hour >= settings.daily_mail_hour_msk else None
    return current_window(p.cohort, now)


def _fit(lines: list[str], room: int) -> list[str]:
    """`lines` while they fit in `room` characters (joined by newlines), then «и ещё N» for the rest."""
    shown: list[str] = []
    for i, line in enumerate(lines):
        rest = len(lines) - i - 1
        more = [f"и ещё {rest}"] if rest else []
        if len("\n".join([*shown, line, *more])) > room:
            break
        shown.append(line)
    if len(shown) < len(lines):
        shown.append(f"и ещё {len(lines) - len(shown)}")
    return shown


def caption(settings: Settings, now: datetime, pairs, skipped: list[str] | None = None) -> str:
    """HTML caption built to fit Telegram's caption limit: values truncated before escaping, lines added while they
    fit, «и ещё N» for the rest. `skipped`: the files not attached (size budget, КП updating), listed after the deals
    in up to a third of the caption."""
    e = html.escape
    head = [f"<b>Сводка робота за {now:%d.%m.%Y %H:%M} МСК</b>", f"Новых подходящих сделок: <b>{len(pairs)}</b>",
            "Excel и КП во вложении."]
    base = settings.public_base_url.rstrip("/")
    url = safe_url(f"{base}/deals") if base else None
    tail = [f'<a href="{e(url, quote=True)}">Список сделок</a>'] if url else []
    room = telegram.MAX_CAPTION - len("\n".join([*head, "", "", *tail])) - 16  # 16: «и ещё N» slack
    skip_block: list[str] = []
    if skipped:
        skip_block = ["", "Не приложены:", *_fit([e(short(x, LINE_TITLE)) for x in skipped], room // 3 - 16)]
    lines = [f"{deal.met}/5 {e(short(lot.title, LINE_TITLE))} - {e(money(lot.nmc))}" for lot, deal in pairs]
    shown = _fit(lines, room - len("\n".join(skip_block)) - 1)
    body = [*head, "", *shown, *skip_block]
    return "\n".join([*body, "", *tail] if tail else body)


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
    done = set(claim.payload.get(SENT_FILES) or [])
    first = claim.payload.get(FIRST_ID)
    try:
        async with sf() as session:
            excel = await builder(session, settings)
            kp, skipped, held = await daily.kp_bundle(session, settings, pairs)
        files = [Attachment(f"sdelki-{now:%Y-%m-%d}.xlsx", excel, XLSX_MIME), *kp]
        todo = [f for f in files if f.filename not in done]  # a retry skips the albums already delivered
        text = caption(settings, now, pairs, skipped)
        if not todo and first is None:  # nothing left to send (never the case on a first attempt)
            first = await telegram.send_message(settings, text, html=True)
        chunks = [todo[i:i + telegram.MAX_GROUP] for i in range(0, len(todo), telegram.MAX_GROUP)]
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1  # the caption goes once, with the last album
            mid = await telegram.send_with_files(settings, text if last else "", chunk)
            first = mid if first is None else first
            done |= {f.filename for f in chunk}
            if not last:
                await deliver.note(sf, claim, **{SENT_FILES: sorted(done), FIRST_ID: first})
    except Exception as exc:  # noqa: BLE001 - recorded, retried on a later tick of the window
        error = str(exc) if isinstance(exc, telegram.TelegramError) else f"build failed: {type(exc).__name__}"
        await deliver.finish_failed(sf, claim, error)
        logger.warning("telegram report %s failed (attempt %s): %s", window, claim.attempt, error)
        return False
    # a deal counts as delivered only when its КП went out (not updating, nothing over the size budget)
    await deliver.finish_sent(sf, claim, message_id=first, window=window,
                              deal_ids=[d.id for _, d in pairs if d.id not in held], attachments=sorted(done))
    return True
