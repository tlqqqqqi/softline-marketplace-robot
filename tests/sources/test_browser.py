"""Shared headless browser: one at a time per process, always closed, hard ceiling; no Playwright needed."""

import asyncio
import subprocess
import sys

import pytest

from mprobot.sources import browser as browser_mod
from mprobot.sources.base import TransportError
from mprobot.sources.browser import BrowserError, browser_session


class FakeLauncher:
    """Records how many fake browsers are alive at once and every close."""

    def __init__(self, hold: float = 0.0, fail_launch: bool = False) -> None:
        self.alive = 0
        self.peak = 0
        self.launched = 0
        self.closed = 0
        self.hold = hold
        self.fail_launch = fail_launch

    async def __call__(self):
        if self.fail_launch:
            raise RuntimeError("chromium did not start")
        self.launched += 1
        self.alive += 1
        self.peak = max(self.peak, self.alive)
        await asyncio.sleep(self.hold)
        token = object()

        async def close() -> None:
            await asyncio.sleep(0)
            self.alive -= 1
            self.closed += 1

        return token, close


async def test_two_concurrent_sessions_never_overlap():
    launcher = FakeLauncher(hold=0.01)
    order: list[str] = []

    async def use(name: str) -> None:
        async with browser_session(launcher=launcher) as browser:
            assert browser is not None
            order.append(f"{name}+")
            await asyncio.sleep(0.02)
            assert launcher.alive == 1
            order.append(f"{name}-")

    await asyncio.gather(use("a"), use("b"), use("c"))
    assert launcher.peak == 1
    assert launcher.launched == launcher.closed == 3
    assert launcher.alive == 0
    # each session finished before the next one started
    assert [order[i][0] for i in range(0, 6, 2)] == [order[i][0] for i in range(1, 6, 2)]


async def test_closed_when_the_body_raises_and_the_slot_is_free_again():
    launcher = FakeLauncher()
    with pytest.raises(ValueError):
        async with browser_session(launcher=launcher):
            raise ValueError("parse blew up")
    assert launcher.closed == 1 and launcher.alive == 0
    async with browser_session(launcher=launcher):
        pass
    assert launcher.closed == 2


async def test_ceiling_turns_a_hung_body_into_a_browser_error_and_closes():
    launcher = FakeLauncher()
    with pytest.raises(BrowserError, match="ceiling"):
        async with browser_session(launcher=launcher, ceiling_s=0.05):
            await asyncio.sleep(5)
    assert launcher.closed == 1 and launcher.alive == 0


async def test_launch_failure_is_a_transport_error_and_releases_the_slot():
    with pytest.raises(BrowserError) as info:
        async with browser_session(launcher=FakeLauncher(fail_launch=True)):
            pass
    assert isinstance(info.value, TransportError)
    launcher = FakeLauncher()
    async with browser_session(launcher=launcher):
        pass
    assert launcher.closed == 1


async def test_waiting_for_the_slot_is_bounded():
    launcher = FakeLauncher()
    started = asyncio.Event()

    async def holder() -> None:
        async with browser_session(launcher=launcher):
            started.set()
            await asyncio.sleep(0.3)

    task = asyncio.create_task(holder())
    await started.wait()
    with pytest.raises(BrowserError, match="another browser"):
        async with browser_session(launcher=launcher, slot_wait_s=0.05):
            pass
    await task
    assert launcher.peak == 1 and launcher.alive == 0


async def test_cancellation_still_closes_the_browser():
    launcher = FakeLauncher()
    entered = asyncio.Event()

    async def run() -> None:
        async with browser_session(launcher=launcher):
            entered.set()
            await asyncio.sleep(5)

    task = asyncio.create_task(run())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.01)
    assert launcher.closed == 1 and launcher.alive == 0
    assert browser_mod.active_browsers() == 0


def test_importing_the_helper_does_not_import_playwright():
    code = "import sys, mprobot.sources.browser; print('playwright' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"
