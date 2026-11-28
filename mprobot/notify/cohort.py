"""Cohort e-mail: the digest sent on the schedule of `notify.cohort` instead of once a day at 09:00 MSK.

The worker calls `run_mail` every tick. mode "daily" hands over to `daily.run_daily` unchanged. Otherwise the current
window is computed in MSK: "every" N hours -> blocks of N hours from MSK midnight (`every4:2026-11-28T08:00`; the last
block of a day is shorter when N does not divide 24), "times" -> the latest listed time today at or before now
(`times:2026-11-28T15:30`; nothing before the first one). Once per window each recipient gets the deals that are new
for them (not listed in any digest or cohort mail sent to them, see `daily.new_deals`, retro excluded), with the same
Excel + КП attachments as the digest. A recipient with nothing new gets no mail.
Idempotency: the window handled last is kept in the `settings` row `notify_cohort_state` ({"window", "at"}), written
only when every recipient is settled (sent, nothing new, or out of attempts); each mail is also claimed under
`email:<recipient>:cohort:<window>` in `notifications`, so a crash between the two never sends twice.
E-mail off (master or `report.email`) sends no mail; `report.telegram` also sends each report (daily or cohort) to
Telegram (`notify.tg_report`). Quiet hours and days off defer a recipient's mail (the window stays open, so it goes
out on the first allowed tick in that window, else its deals wait for the next one) unless urgent_always is on and a
new deal's КП deadline is less than 24 h away.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from mprobot.config import Settings
from mprobot.db.models import Setting
from mprobot.notify import daily, deliver, prefs, tg_report
from mprobot.notify.daily import EVENT_COHORT, MSK, ExcelBuilder
from mprobot.notify.mail import mail_enabled, transport_ready
from mprobot.notify.recipients import effective_recipients

logger = logging.getLogger("mprobot.notify.cohort")

STATE_KEY = "notify_cohort_state"
SUBJECT = "Робот маркетплейсов ПО: новые сделки на {now:%H:%M %d.%m.%Y}, новых сделок {count}"

__all__ = ["EVENT_COHORT", "STATE_KEY", "current_window", "run_mail"]


def current_window(c: prefs.CohortSettings, now: datetime) -> str | None:
    """The id of the cohort window `now` (MSK) falls in; None in mode "daily" or before today's first listed time."""
    now = now.astimezone(MSK)
    if c.mode == "every":
        start = now.hour // c.every_hours * c.every_hours
        return f"every{c.every_hours}:{now:%Y-%m-%d}T{start:02d}:00"
    if c.mode == "times":
        due = [t for t in c.times if t <= f"{now:%H:%M}"]
        return f"times:{now:%Y-%m-%d}T{max(due)}" if due else None
    return None


async def _last_window(sf: async_sessionmaker) -> str | None:
    async with sf() as session:
        row = await session.scalar(select(Setting.value).where(Setting.key == STATE_KEY))
    return row.get("window") if isinstance(row, dict) else None


async def _record_window(sf: async_sessionmaker, window: str, now: datetime) -> None:
    value = {"window": window, "at": now.isoformat()}
    async with sf() as session, session.begin():
        stmt = insert(Setting).values(key=STATE_KEY, value=value)
        await session.execute(stmt.on_conflict_do_update(index_elements=[Setting.key],
                                                         set_={"value": value, "updated_at": func.now()}))


async def run_mail(sf: async_sessionmaker, settings: Settings, now: datetime | None = None,
                   excel_builder: ExcelBuilder | None = None) -> list[str]:
    """This tick's scheduled report (digest or cohort, per `notify.cohort.mode`) on every report channel
    (`notify.report`): e-mail, then Telegram (`notify.tg_report`). Returns the e-mail recipients sent to, plus
    "telegram:<chat>" when the Telegram report went out on this call."""
    now = (now or datetime.now(UTC)).astimezone(MSK)
    async with sf() as session:
        settings = await prefs.with_chat(session, settings)  # the chat id edited in Settings wins over env
        p = await prefs.notify_settings(session, settings)
    sent = []
    try:
        sent = await _run_email(sf, settings, now, excel_builder, p)
    finally:  # an e-mail problem never blocks the Telegram report
        try:
            if await tg_report.run(sf, settings, p, now, excel_builder or daily.default_excel_builder()):
                sent.append(f"telegram:{settings.telegram_chat_id}")
        except Exception:  # noqa: BLE001
            logger.exception("telegram report failed")
    return sent


async def _run_email(sf: async_sessionmaker, settings: Settings, now: datetime, excel_builder: ExcelBuilder | None,
                     p: prefs.NotifySettings) -> list[str]:
    if not transport_ready(settings) or not prefs.report_email(p):
        return []
    if p.cohort.mode == "daily":
        return await daily.run_daily(sf, settings, now=now, excel_builder=excel_builder)
    async with sf() as session:
        recipients = await effective_recipients(session, settings)
    if not mail_enabled(settings, recipients):
        return []
    window = current_window(p.cohort, now)
    if window is None or window == await _last_window(sf):
        return []
    builder = excel_builder or daily.default_excel_builder()
    sent, settled = [], True
    for recipient in recipients:
        try:
            async with sf() as session:
                pending = await daily.new_deals(session, settings, recipient, now, p.min_fit)
            if not pending:
                continue
            urgent = any(prefs.is_urgent(lot.kp_deadline, now) for lot, _ in pending)
            if not prefs.may_send(p, now, urgent=urgent):
                settled = False
                continue
            outcome = await daily.send_digest(sf, settings, recipient, now, builder, p, event=EVENT_COHORT,
                                              key=f"email:{recipient.strip().lower()}:cohort:{window}",
                                              subject=SUBJECT)
        except Exception:  # noqa: BLE001 - one recipient never blocks the others
            logger.exception("cohort mail to %s failed", recipient)
            settled = False
            continue
        if outcome == deliver.DONE:
            sent.append(recipient)
        elif outcome not in (daily.ALREADY, deliver.EXHAUSTED):
            settled = False
    if settled:
        await _record_window(sf, window, now)
    return sent
