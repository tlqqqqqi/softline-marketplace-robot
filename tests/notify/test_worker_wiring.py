"""build_handlers: lane handlers by documented module path; daily mail scheduled inside the tick."""

import sys
import textwrap
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Notification
from mprobot.notify import stage as notify_stage
from mprobot.worker import STAGE_HANDLER_PATHS, Worker, build_handlers

MSK = timezone(timedelta(hours=3))


def test_every_step_has_a_documented_path_and_missing_modules_are_skipped():
    assert set(STAGE_HANDLER_PATHS) == {s.name for s in stages.STEPS}
    handlers = build_handlers({"prefilter": "mprobot.no_such_lane_module:handle",
                               "notify": "mprobot.notify.stage:handle"})
    assert handlers == {"notify": notify_stage.handle}
    assert build_handlers()["notify"] is notify_stage.handle


def test_a_lane_module_with_a_broken_import_fails_loudly(tmp_path, monkeypatch):
    (tmp_path / "lane_broken_mod.py").write_text("import not_installed_dependency_xyz\nasync def handle(*a): ...\n")
    (tmp_path / "lane_no_attr.py").write_text(textwrap.dedent("async def other(*a): ...\n"))
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError, match="not_installed_dependency_xyz"):
        build_handlers({"prefilter": "lane_broken_mod:handle"})
    with pytest.raises(AttributeError):
        build_handlers({"prefilter": "lane_no_attr:handle"})
    sys.modules.pop("lane_broken_mod", None)
    sys.modules.pop("lane_no_attr", None)


async def test_run_once_sends_the_daily_mail_once_per_date(session_factory, smtp_server, tmp_path):
    settings = Settings(_env_file=None, smtp_host="127.0.0.1", smtp_port=smtp_server.port, smtp_password="",
                        recipient="a@example.test", data_dir=tmp_path, daily_mail_hour_msk=9)
    clock = iter([datetime(2026, 11, 28, 8, 0, tzinfo=MSK), datetime(2026, 11, 28, 9, 1, tzinfo=MSK),
                  datetime(2026, 11, 28, 9, 2, tzinfo=MSK)])

    async def excel(session, s):
        return b"PK"

    worker = Worker(settings, session_factory, handlers={}, descriptors={}, excel_builder=excel,
                    clock=lambda: next(clock))
    for _ in range(3):
        await worker.run_once()
    assert len(smtp_server.inbox) == 1
    async with session_factory() as s:
        assert (await s.execute(select(Notification.status))).scalars().all() == ["sent"]
