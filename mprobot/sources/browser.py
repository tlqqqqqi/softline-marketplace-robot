"""Shared headless Chromium for browser-only platforms: one browser at a time, always closed.

Some platforms cannot be read with plain HTTP: РТС-тендер signs its search request in page JS, and
Закупки360 hands its data only to a client that ran its JS challenge. Their plugins drive a real
headless Chromium through this module, and only through it.

Guarantees:

- at most one browser per process. The slot is an asyncio lock (per event loop) plus a
  process-wide counter checked under it, so even two loops cannot launch a second Chromium; a
  caller that cannot get the slot within `slot_wait_s` gets a `BrowserError`, never a second
  browser. The worker collects platforms one after another, so the wait is normally zero;
- the browser is closed when the `browser_session` block ends, whatever happens inside (error,
  timeout, cancellation); closing is shielded from cancellation and bounded in time;
- a hard ceiling on the whole session (`ceiling_s`) and default timeouts on every page
  (`new_page`), so a hung navigation cannot keep the memory spike alive;
- memory-lean launch: headless, no sandbox (the worker runs in docker as root), no /dev/shm use,
  no GPU, and `new_page` aborts images, media and fonts by default.

Playwright is imported lazily inside the default launcher, so importing this module (tests, the
web image) does not need it. Failures surface as `BrowserError`, a `TransportError`: the runner
records the platform's run as failed and moves on.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from mprobot.sources.base import TransportError

logger = logging.getLogger(__name__)

# Server launch flags: no sandbox (root in docker), small /dev/shm in containers, no GPU on a VPS.
LAUNCH_ARGS: tuple[str, ...] = ("--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu")
# Resources neither the challenge nor the search needs; dropping them trims the memory spike.
BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
# navigator.webdriver === true is what anti-bot gates look for in headless Chromium.
WEBDRIVER_PATCH = "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

PAGE_TIMEOUT_S = 45.0  # default for every page action and navigation
SESSION_CEILING_S = 180.0  # the whole browser session, launch to close
SLOT_WAIT_S = 60.0  # how long to wait for another browser to finish
CLOSE_TIMEOUT_S = 10.0

Closer = Callable[[], Awaitable[None]]
# launcher() -> (browser, close). The default starts Playwright Chromium; tests pass a fake.
Launcher = Callable[[], Awaitable[tuple[Any, Closer]]]


class BrowserError(TransportError):
    """The headless browser could not do its job (launch, slot, ceiling, page)."""


_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_active = 0


def active_browsers() -> int:
    """How many browsers this process holds right now (0 or 1)."""
    return _active


def _slot_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


async def launch_chromium() -> tuple[Any, Closer]:
    """Start Playwright and a headless Chromium with the lean flags; returns (browser, close)."""
    from playwright.async_api import async_playwright  # lazy: only the worker image has it

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.launch(headless=True, args=list(LAUNCH_ARGS))
    except BaseException:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(playwright.stop(), CLOSE_TIMEOUT_S)
        raise

    async def close() -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(browser.close(), CLOSE_TIMEOUT_S)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(playwright.stop(), CLOSE_TIMEOUT_S)

    return browser, close


@contextlib.asynccontextmanager
async def browser_session(
    *, launcher: Launcher | None = None, ceiling_s: float = SESSION_CEILING_S, slot_wait_s: float = SLOT_WAIT_S,
) -> AsyncIterator[Any]:
    """Hold the process's only browser for the block; launch on entry, always close on exit."""
    global _active
    lock = _slot_lock()
    try:
        await asyncio.wait_for(lock.acquire(), slot_wait_s)
    except TimeoutError as exc:
        raise BrowserError(f"another browser is still running after {slot_wait_s:g}s") from exc
    try:
        if _active:
            raise BrowserError("another browser is running in this process")
        _active += 1
        try:
            try:
                async with asyncio.timeout(ceiling_s):
                    try:
                        browser, close = await (launcher or launch_chromium)()
                    except Exception as exc:  # noqa: BLE001 - any launch failure is a transport failure
                        raise BrowserError(f"browser launch failed: {type(exc).__name__}: {exc}") from exc
                    try:
                        yield browser
                    finally:
                        await asyncio.shield(close())
            except TimeoutError as exc:
                raise BrowserError(f"browser session hit its {ceiling_s:g}s ceiling") from exc
        finally:
            _active -= 1
    finally:
        lock.release()


async def _abort_heavy(route: Any) -> None:
    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
        await route.abort()
    else:
        await route.continue_()


async def new_page(
    browser: Any, *, user_agent: str = BROWSER_UA, timeout_s: float = PAGE_TIMEOUT_S, block_heavy: bool = True,
    hide_webdriver: bool = True,
) -> tuple[Any, Any]:
    """A fresh context + page with a browser UA and hard default timeouts; returns (context, page)."""
    context = await browser.new_context(user_agent=user_agent, viewport={"width": 1400, "height": 900})
    context.set_default_timeout(timeout_s * 1000)
    context.set_default_navigation_timeout(timeout_s * 1000)
    if hide_webdriver:
        await context.add_init_script(WEBDRIVER_PATCH)
    page = await context.new_page()
    if block_heavy:
        await page.route("**/*", _abort_heavy)
    return context, page
