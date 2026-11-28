"""Notification settings: the `settings` row `notify` (jsonb), edited in the web app, read on every worker tick.

Fields (all optional in the row, defaults below): min_fit 3|4|5 (a deal with met >= min_fit is announced and listed in
the daily digest as new), telegram / email channel toggles, quiet_start / quiet_end "HH:MM" MSK (the window may wrap
midnight; a half-set or empty window is no window), days_off [0..6] (Mon=0, MSK calendar), urgent_always (a deal whose
КП deadline is less than URGENT away goes out even in quiet time or on a day off).
Quiet time and days off never drop a Telegram message: the lot waits in its pre-notify stage (see `notify.stage`).
cohort {mode, every_hours, times}: when the e-mail goes out (see `notify.cohort`). mode "daily" (default) is the
09:00 digest; "every" mails the deals new since the previous mail every `every_hours` (1..24) hours, windows
anchored at MSK midnight; "times" mails at each "HH:MM" MSK of `times` (1..6 entries). A PUT replaces cohort as a
whole (sub-fields left out take their defaults).
instant {telegram, email} / report {telegram, email}: which channel carries which kind of message. instant = a message
per new qualifying deal with its КП files (default: Telegram only); report = the scheduled report with Excel + КП
(default: e-mail only). A channel sends a kind iff its master switch (`telegram` / `email`) is not false AND the cell is
on. A PUT merges instant / report cell by cell (only the cells sent change) and turns the master of every channel
whose cell it sends on, so the web app edits only cells (it sends a channel's other cells explicitly when the master
was off, so a cell default never silently starts sending).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, time, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator, model_validator
from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mprobot.config import Settings
from mprobot.db.models import Setting

logger = logging.getLogger("mprobot.notify")

KEY = "notify"
MSK = timezone(timedelta(hours=3))
URGENT = timedelta(hours=24)
HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"
MATRIX = ("instant", "report")  # merged per cell on save (`merge`)


class CohortSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["daily", "every", "times"] = "daily"
    every_hours: int = Field(default=4, ge=1, le=24)
    times: list[str] = Field(default_factory=list, max_length=6)

    @field_validator("times")
    @classmethod
    def _times(cls, v: list[str]) -> list[str]:
        if any(not re.match(HHMM, t) for t in v):
            raise ValueError("время ЧЧ:ММ (МСК)")
        return sorted(set(v))

    @model_validator(mode="after")
    def _times_needed(self) -> CohortSettings:
        if self.mode == "times" and not self.times:
            raise ValueError("для режима times нужно хотя бы одно время")
        return self


class InstantChannels(BaseModel):
    """Where a new qualifying deal goes at once (with its КП files)."""

    model_config = ConfigDict(extra="forbid")

    telegram: StrictBool = True
    email: StrictBool = False


class ReportChannels(BaseModel):
    """Where the scheduled report (daily digest or cohort window: Excel + КП) goes."""

    model_config = ConfigDict(extra="forbid")

    telegram: StrictBool = False
    email: StrictBool = True


class NotifySettings(BaseModel):
    """Also the PUT patch: only the fields sent are applied (`exclude_unset`), so an explicit null is validated."""

    model_config = ConfigDict(extra="forbid")

    min_fit: Literal[3, 4, 5] = 4
    telegram: bool = True
    email: bool = True
    quiet_start: str | None = Field(default=None, pattern=HHMM)
    quiet_end: str | None = Field(default=None, pattern=HHMM)
    days_off: list[int] = Field(default_factory=list, max_length=7)
    urgent_always: bool = True
    cohort: CohortSettings = Field(default_factory=CohortSettings)
    instant: InstantChannels = Field(default_factory=InstantChannels)
    report: ReportChannels = Field(default_factory=ReportChannels)

    @field_validator("days_off")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in v):
            raise ValueError("день недели 0..6 (Пн=0)")
        return sorted(set(v))


def instant_telegram(p: NotifySettings) -> bool:
    return p.telegram and p.instant.telegram


def instant_email(p: NotifySettings) -> bool:
    return p.email and p.instant.email


def report_telegram(p: NotifySettings) -> bool:
    return p.telegram and p.report.telegram


def report_email(p: NotifySettings) -> bool:
    return p.email and p.report.email


async def stored(session: AsyncSession) -> NotifySettings:
    """The row as saved (defaults for missing fields); a corrupt row falls back to the defaults."""
    row = await session.scalar(select(Setting.value).where(Setting.key == KEY))
    if not isinstance(row, dict):
        return NotifySettings()
    try:
        return NotifySettings.model_validate(row)
    except ValidationError:
        logger.warning("settings row %r is invalid, using the defaults", KEY)
        return NotifySettings()


async def notify_settings(session: AsyncSession, settings: Settings) -> NotifySettings:
    """Effective settings: the stored row with Telegram off when the bot token / chat id are not configured."""
    p = await stored(session)
    if not settings.telegram_enabled:
        p = p.model_copy(update={"telegram": False})
    return p


async def merge(session: AsyncSession, patch: NotifySettings) -> None:
    """Apply a PUT patch in ONE statement: only the fields sent (`exclude_unset`) are merged into the stored object
    with jsonb `||` on the row as committed (the upsert locks it), so concurrent edits of different fields all land.
    A missing or non-object row is replaced by the patch."""
    fields = patch.model_dump(mode="json", exclude_unset=True)
    for box in MATRIX:  # saving a cell turns its channel's master on: the matrix cells alone then decide
        for channel in fields.get(box) or {}:
            fields[channel] = True
    stmt = insert(Setting).values(key=KEY, value=fields)
    merged = Setting.value.op("||")(stmt.excluded.value)
    for box in MATRIX:  # the channel matrix merges cell by cell: a stale tab never rewrites a cell it did not send
        if box in fields:
            old = case((func.jsonb_typeof(Setting.value[box]) == "object", Setting.value[box]),
                       else_=func.jsonb_build_object())
            merged = merged.op("||")(func.jsonb_build_object(box, old.op("||")(stmt.excluded.value[box])))
    merged_value = case((func.jsonb_typeof(Setting.value) == "object", merged), else_=stmt.excluded.value)
    await session.execute(stmt.on_conflict_do_update(
        index_elements=[Setting.key], set_={"value": merged_value, "updated_at": func.now()}))


def _hhmm(value: str) -> time:
    h, m = value.split(":")
    return time(int(h), int(m))


def in_quiet(p: NotifySettings, now: datetime) -> bool:
    if not p.quiet_start or not p.quiet_end or p.quiet_start == p.quiet_end:
        return False
    t, start, end = now.astimezone(MSK).time(), _hhmm(p.quiet_start), _hhmm(p.quiet_end)
    if start < end:
        return start <= t < end
    return t >= start or t < end  # wraps midnight


def is_day_off(p: NotifySettings, now: datetime) -> bool:
    return now.astimezone(MSK).weekday() in p.days_off


def is_urgent(deadline: datetime | None, now: datetime) -> bool:
    return deadline is not None and now < deadline < now + URGENT


def may_send(p: NotifySettings, now: datetime, *, urgent: bool) -> bool:
    if urgent and p.urgent_always:
        return True
    return not is_day_off(p, now) and not in_quiet(p, now)


CHAT_KEY = "telegram_chat_id"
CHAT_RE = r"^(-?\d{5,20}|@[A-Za-z][A-Za-z0-9_]{4,31})$"


async def with_chat(session: AsyncSession, settings: Settings) -> Settings:
    """Settings with the Telegram chat id edited in the web app (settings row `telegram_chat_id`) over env
    TELEGRAM_CHAT_ID; an empty or missing row keeps the env value."""
    row = await session.scalar(select(Setting.value).where(Setting.key == CHAT_KEY))
    if isinstance(row, str) and row.strip():
        return settings.model_copy(update={"telegram_chat_id": row.strip()})
    return settings
