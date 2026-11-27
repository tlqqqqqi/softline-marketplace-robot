"""build_handlers: lane handlers by documented module path; daily mail scheduled inside the tick."""

import logging
import sys
import textwrap
import types
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from mprobot.config import Settings
from mprobot.core import stages
from mprobot.db.models import Notification
from mprobot.notify import stage as notify_stage
from mprobot.worker import STAGE_HANDLER_PATHS, Worker, build_handlers

MSK = timezone(timedelta(hours=3))


def test_handler_paths_point_at_the_real_lane_modules():
    assert STAGE_HANDLER_PATHS == {
        "prefilter": "mprobot.core.stage_rules:prefilter_stage",
        "score": "mprobot.core.stage_rules:score_stage",
        "classify": "mprobot.core.stage_llm:classify_stage",
        "read_docs": "mprobot.core.stage_llm:read_docs_stage",
        "match": "mprobot.core.stage_llm:match_stage",
        "kp": "mprobot.kp.stage:handle",
        "notify": "mprobot.notify.stage:handle",
    }
    assert set(STAGE_HANDLER_PATHS) == {s.name for s in stages.STEPS}
    assert build_handlers()["notify"] is notify_stage.handle


@pytest.fixture
def lane_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("WORKER_STRICT_HANDLERS", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    names = []

    def write(name, code):
        (tmp_path / f"{name}.py").write_text(textwrap.dedent(code))
        names.append(name)

    yield write
    for name in names:
        sys.modules.pop(name, None)


def test_missing_module_or_attribute_warns_and_waits_in_dev(lane_dir, caplog):
    lane_dir("lane_no_attr", "async def other(session, lot, settings): ...\n")
    with caplog.at_level(logging.WARNING, logger="mprobot.worker"):
        handlers = build_handlers({"prefilter": "mprobot.no_such_lane_module:handle",
                                   "score": "lane_no_attr:score_stage",
                                   "notify": "mprobot.notify.stage:handle"})
    assert handlers == {"notify": notify_stage.handle}
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("prefilter" in m for m in warned) and any("score" in m for m in warned)


@pytest.mark.parametrize("target", ["mprobot.no_such_lane_module:handle", "lane_no_attr:score_stage"])
def test_strict_mode_makes_any_missing_handler_fatal(lane_dir, monkeypatch, target):
    lane_dir("lane_no_attr", "async def other(session, lot, settings): ...\n")
    monkeypatch.setenv("WORKER_STRICT_HANDLERS", "1")
    with pytest.raises(RuntimeError, match="prefilter"):
        build_handlers({"prefilter": target})


def test_a_lane_module_with_a_broken_import_fails_loudly(lane_dir):
    lane_dir("lane_broken_mod", "import not_installed_dependency_xyz\nasync def handle(s, l, c): ...\n")
    with pytest.raises(ModuleNotFoundError, match="not_installed_dependency_xyz"):
        build_handlers({"prefilter": "lane_broken_mod:handle"})


@pytest.mark.parametrize("code", [
    "def handle(session, lot, settings): ...\n",  # not async
    "async def handle(session, lot): ...\n",  # two params
    "async def handle(session, lot, settings, extra): ...\n",  # a required fourth
    "handle = 42\n",
])
def test_an_invalid_handler_is_fatal_at_start(lane_dir, code):
    lane_dir("lane_bad_sig", code)
    with pytest.raises(TypeError, match="prefilter"):
        build_handlers({"prefilter": "lane_bad_sig:handle"})


async def test_seed_platforms_marks_catalogue_platforms_inactive_when_the_module_exists(
        session_factory, monkeypatch):
    calls = []

    async def upsert_inactive(session, skip_ids):
        calls.append(set(skip_ids))

    fake = types.ModuleType("mprobot.sources.inactive")
    fake.upsert_inactive = upsert_inactive
    monkeypatch.setitem(sys.modules, "mprobot.sources.inactive", fake)
    descriptors = {d.id: d for d in [_descriptor("alpha"), _descriptor("beta")]}
    await Worker(Settings(_env_file=None), session_factory, handlers={}, descriptors=descriptors).seed_platforms()
    assert calls == [{"alpha", "beta"}]


async def test_seed_platforms_without_the_inactive_module(session_factory, monkeypatch):
    monkeypatch.setitem(sys.modules, "mprobot.sources.inactive", None)  # import raises ModuleNotFoundError
    await Worker(Settings(_env_file=None), session_factory, handlers={}, descriptors={}).seed_platforms()


def _descriptor(name):
    from mprobot.sources.base import SourceDescriptor

    return SourceDescriptor(id=name, title=name.title(), transport="direct", allowlist=frozenset(),
                            factory=lambda s, c: None)


async def test_run_once_sends_the_daily_mail_once_per_date(session_factory, smtp_server, tmp_path):
    settings = Settings(_env_file=None, smtp_host="127.0.0.1", smtp_port=smtp_server.port, smtp_password="",
                        recipient="a@example.test", data_dir=tmp_path, daily_mail_hour_msk=9,
                        smtp_mode="catcher")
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


async def test_the_first_tick_seeds_the_real_inactive_platforms(session_factory):
    from mprobot.db.models import Platform
    from mprobot.sources.inactive import INACTIVE

    worker = Worker(Settings(_env_file=None), session_factory, handlers={}, descriptors={})
    await worker.seed_platforms()
    await worker.seed_platforms()  # idempotent
    async with session_factory() as s:
        rows = {p.name: p for p in (await s.execute(select(Platform))).scalars()}
    assert {p.id for p in INACTIVE} <= set(rows)
    assert not any(rows[p.id].enabled for p in INACTIVE)
