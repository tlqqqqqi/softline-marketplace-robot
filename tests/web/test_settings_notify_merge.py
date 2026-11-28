"""Notification preferences are merged in the database: two concurrent PUTs that change different fields both land."""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from mprobot.db.models import Setting
from mprobot.notify import prefs
from mprobot.notify.prefs import NotifySettings
from mprobot.web import runtime_settings
from mprobot.web.schemas import SettingsIn


async def _waiting_on_a_lock(sf) -> None:
    async with sf() as s:
        for _ in range(200):
            if await s.scalar(text("select count(*) from pg_stat_activity where datname = current_database() "
                                   "and wait_event_type = 'Lock'")):
                return
            await asyncio.sleep(0.05)
    raise AssertionError("the second save never waited for the first one")


async def test_concurrent_channel_and_quiet_hour_edits_both_survive(session_factory):
    async with session_factory() as s, s.begin():
        s.add(Setting(key=prefs.KEY, value={"telegram": True, "email": True, "min_fit": 5}))

    async def quiet_hours():
        async with session_factory() as s, s.begin():
            await runtime_settings.save(s, SettingsIn(notify=NotifySettings(quiet_start="22:00", quiet_end="07:00")))

    async with session_factory() as first:
        await first.begin()
        await runtime_settings.save(first, SettingsIn(notify=NotifySettings(telegram=False)))  # not committed yet
        second = asyncio.create_task(quiet_hours())
        await _waiting_on_a_lock(session_factory)
        await first.commit()
    await second

    async with session_factory() as s:
        got = await prefs.stored(s)
    assert (got.telegram, got.email, got.min_fit, got.quiet_start, got.quiet_end) == (False, True, 5, "22:00", "07:00")


async def test_a_patch_changes_only_the_fields_sent_and_null_clears_a_bound(session_factory):
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn(notify=NotifySettings(quiet_start="23:00", quiet_end="06:00",
                                                                       days_off=[6, 5])))
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn(notify=NotifySettings(quiet_end=None, email=False)))
    async with session_factory() as s:
        got = await prefs.stored(s)
        raw = await s.scalar(text("select value from settings where key = 'notify'"))
    assert (got.quiet_start, got.quiet_end, got.days_off, got.email, got.telegram) == ("23:00", None, [5, 6], False,
                                                                                         True)
    assert set(raw) == {"quiet_start", "quiet_end", "days_off", "email"}  # only what was ever sent is stored


async def test_channel_matrix_cells_merge_one_by_one(session_factory):
    async with session_factory() as s, s.begin():
        s.add(Setting(key=prefs.KEY, value={"instant": {"telegram": True, "email": False},
                                            "report": {"telegram": False, "email": True}}))
    # one tab turns instant Telegram off; a stale tab then turns instant e-mail on, sending only that cell
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn.model_validate({"notify": {"instant": {"telegram": False}}}))
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn.model_validate({"notify": {"instant": {"email": True},
                                                                             "report": {"telegram": True}}}))
    async with session_factory() as s:
        got = await prefs.stored(s)
    assert (got.instant.telegram, got.instant.email) == (False, True)
    assert (got.report.telegram, got.report.email) == (True, True)


async def test_a_cell_patch_over_a_corrupt_nested_value_still_lands(session_factory):
    async with session_factory() as s, s.begin():
        s.add(Setting(key=prefs.KEY, value={"instant": "junk", "min_fit": 5}))
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn.model_validate({"notify": {"instant": {"email": True}}}))
    async with session_factory() as s:
        raw = await s.scalar(text("select value from settings where key = 'notify'"))
    assert raw == {"instant": {"email": True}, "email": True, "min_fit": 5}


async def test_a_corrupt_stored_row_is_replaced_by_the_patch(session_factory):
    async with session_factory() as s, s.begin():
        s.add(Setting(key=prefs.KEY, value=["not", "an", "object"]))
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn(notify=NotifySettings(min_fit=3)))
    async with session_factory() as s:
        assert (await prefs.stored(s)).min_fit == 3


async def test_a_cell_save_turns_its_channel_master_on_and_only_the_cells_sent_decide(session_factory):
    # an old row: Telegram off, no matrix (instant.telegram defaults to true); the UI ticks only Telegram reports and
    # sends the other Telegram cell explicitly false
    async with session_factory() as s, s.begin():
        s.add(Setting(key=prefs.KEY, value={"telegram": False, "email": True}))
    async with session_factory() as s, s.begin():
        await runtime_settings.save(s, SettingsIn.model_validate({"notify": {"report": {"telegram": True},
                                                                             "instant": {"telegram": False}}}))
    async with session_factory() as s:
        got = await prefs.stored(s)
    assert got.telegram is True
    assert (prefs.report_telegram(got), prefs.instant_telegram(got)) == (True, False)
    assert (prefs.report_email(got), prefs.instant_email(got)) == (True, False)  # e-mail untouched
