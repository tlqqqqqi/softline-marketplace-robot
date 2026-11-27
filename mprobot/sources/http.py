"""Fail-closed HTTP layer for platform plugins and outbound services.

Three transports, chosen by the registry from a plugin's descriptor, never by the plugin:

- `direct`: no proxy, `trust_env=False`, certifi trust; host allowlist enforced when given;
- `ru`: RU egress. On the Russian VPS it goes direct; `RU_PROXY_URL` (socks5 -> socks5h, so DNS is
  resolved by the proxy) is used when set. Mintsifry root + 2024 sub CA trusted on top of certifi;
  exact-host allowlist, https only;
- `gov`: state-adjacent platforms through `GOV_PROXY_URL` - a static http(s) proxy (name in
  CONNECT is fine) or a residential socks5 proxy that filters by domain name, for which the host
  is resolved locally and the proxy is reached by IP (`_LocalResolveTransport`).

The allowlist hook raises BEFORE any network I/O, so a bug that builds a foreign URL never leaves
the machine through the wrong route.

Name-collision convention: the domain `TransportError` is imported bare (we RAISE it), httpx
errors are always referenced as `httpx.*` (we CATCH them).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import ssl
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import certifi
import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from tenacity.wait import wait_base

from mprobot.sources.base import RateLimitError, SourceDescriptor, TransportConfigError, TransportError

if TYPE_CHECKING:
    from mprobot.config import Settings

logger = logging.getLogger(__name__)

# Mintsifry root (CN=Russian Trusted Root CA, from the Gosuslugi CDN, valid 2022-03-01..2032-02-27)
# and its 2024 intermediate (CN=Russian Trusted Sub CA, from the leaf's AIA, valid 2024-07-15..
# 2029-07-19). Several state hosts do not serve the intermediate in their TLS chain, so both are
# needed. SHA-256 pins live in tests/sources/test_http.py. Paths resolve to the repo checkout:
# the deploy image copies the whole tree, certs/ included.
_CERTS_DIR = Path(__file__).resolve().parents[2] / "certs"
RU_ROOT_CA_PATH = _CERTS_DIR / "russian_trusted_root_ca.pem"
RU_SUB_CA_PATH = _CERTS_DIR / "russian_trusted_sub_ca_2024.pem"

DEFAULT_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

# Identifiable on purpose: some portals answer 404 to the anonymous `python-httpx/x.y` default.
# Not an anti-bot bypass - a public page, the same request a person makes.
USER_AGENT = "mprobot/0.1 (+software marketplace monitoring)"
LLM_USER_AGENT = "mprobot/0.1"


def normalize_ru_proxy_url(url: str | None) -> str | None:
    """RU proxy with remote DNS (socks5 -> socks5h); empty -> None (direct). Non-SOCKS rejected."""
    if not url:
        return None
    scheme, sep, rest = url.partition("://")
    if not sep:
        raise ValueError(f"ru_proxy_url has no scheme: {url!r}")
    if scheme == "socks5h":
        return url
    if scheme == "socks5":
        return f"socks5h://{rest}"
    raise ValueError(f"ru_proxy_url must be socks5:// or socks5h:// (got scheme {scheme!r})")


def normalize_egress_proxy_url(url: str | None) -> str | None:
    """Foreign egress (OpenRouter, Telegram): socks5/socks5h -> socks5, http(s) as is, empty -> None."""
    if not url:
        return None
    scheme, sep, rest = url.partition("://")
    if not sep:
        raise ValueError(f"egress_proxy_url has no scheme: {url!r}")
    if scheme in ("socks5", "socks5h"):
        return f"socks5://{rest}"
    if scheme in ("http", "https"):
        return url
    raise ValueError(f"egress_proxy_url scheme {scheme!r} is not socks5 or http(s)")


def normalize_gov_proxy_url(url: str | None) -> str | None:
    """Gov proxy: http(s):// as is (static, filtered by client IP) or socks5:// (local DNS); empty -> None."""
    if not url:
        return None
    scheme, sep, rest = url.partition("://")
    if not sep:
        raise ValueError(f"gov_proxy_url has no scheme: {url!r}")
    if scheme in ("socks5", "socks5h"):
        return f"socks5://{rest}"
    if scheme in ("http", "https"):
        return url
    raise ValueError(f"gov_proxy_url must be http(s):// or socks5:// (got scheme {scheme!r})")


def make_ru_ssl_context() -> ssl.SSLContext:
    """Strict SSLContext: certifi + Mintsifry root + sub CA. Verification is never relaxed."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.load_verify_locations(cafile=str(RU_ROOT_CA_PATH))
    ctx.load_verify_locations(cafile=str(RU_SUB_CA_PATH))
    return ctx


def _allowlist_hook(allowlist: frozenset[str], label: str) -> Callable:
    """Request hook: https only, host must be in `allowlist`. Raises before network I/O."""

    async def _enforce_allowlist(request: httpx.Request) -> None:
        if request.url.scheme != "https":
            raise RuntimeError(f"fail-closed: scheme {request.url.scheme!r} is not https")
        host = request.url.host
        if host not in allowlist:
            raise RuntimeError(f"fail-closed: host {host!r} is not in the {label} allowlist")

    return _enforce_allowlist


# --- local DNS for a residential SOCKS gov proxy ------------------------------------------------
# httpx over SOCKS always sends the host NAME to the proxy; a residential provider that blocks
# state hosts by name then refuses. We resolve locally, connect by IP and restore SNI/Host, so TLS
# still verifies against the real name.
_DNS_TTL_SECONDS = 300.0
_dns_cache: dict[str, tuple[str, float]] = {}


async def _resolve_ipv4(host: str) -> str:
    now = time.monotonic()
    hit = _dns_cache.get(host)
    if hit is not None and hit[1] > now:
        return hit[0]
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"no A record for {host!r}")
    ip = infos[0][4][0]
    _dns_cache[host] = (ip, now + _DNS_TTL_SECONDS)
    return ip


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class _LocalResolveTransport(httpx.AsyncBaseTransport):
    """Resolve the host locally, go to the inner transport by IP, keep SNI and Host on the name."""

    def __init__(self, inner: httpx.AsyncBaseTransport):
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if not _is_ip_literal(host):
            ip = await _resolve_ipv4(host)
            request.extensions = {**request.extensions, "sni_hostname": host}
            port = request.url.port
            request.headers["Host"] = host if port in (None, 443) else f"{host}:{port}"
            request.url = request.url.copy_with(host=ip)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class _UseSettingsProxy:
    """Sentinel: make_ru_client takes the proxy from settings.ru_proxy_url."""


_USE_SETTINGS_PROXY = _UseSettingsProxy()


def make_ru_client(
    settings: Settings,
    allowlist: frozenset[str],
    *,
    proxy: str | None | _UseSettingsProxy = _USE_SETTINGS_PROXY,
    local_resolve: bool = False,
) -> httpx.AsyncClient:
    """Client for Russian hosts: pinned trust, exact-host allowlist, optional proxy."""
    if not allowlist:
        raise ValueError("ru client requires a non-empty allowlist (fail-closed)")
    if isinstance(proxy, _UseSettingsProxy):
        proxy = normalize_ru_proxy_url(settings.ru_proxy_url)
    headers = {"User-Agent": USER_AGENT}
    event_hooks = {"request": [_allowlist_hook(allowlist, "RU")]}
    if local_resolve:
        inner = httpx.AsyncHTTPTransport(
            proxy=httpx.Proxy(proxy) if proxy else None,
            trust_env=False,
            verify=make_ru_ssl_context(),
        )
        return httpx.AsyncClient(
            transport=_LocalResolveTransport(inner),
            timeout=DEFAULT_TIMEOUT,
            headers=headers,
            event_hooks=event_hooks,
        )
    return httpx.AsyncClient(
        proxy=proxy,
        trust_env=False,
        verify=make_ru_ssl_context(),
        timeout=DEFAULT_TIMEOUT,
        headers=headers,
        event_hooks=event_hooks,
    )


def make_direct_client(
    allowlist: frozenset[str] | None = None, *, proxy: str | None = None
) -> httpx.AsyncClient:
    """No environment influence, certifi-only trust (no Mintsifry CA). Allowlist enforced if given."""
    hooks = {"request": [_allowlist_hook(frozenset(allowlist), "direct")]} if allowlist else {}
    return httpx.AsyncClient(
        trust_env=False,
        proxy=proxy,
        timeout=DEFAULT_TIMEOUT,
        headers={"User-Agent": USER_AGENT},
        event_hooks=hooks,
    )


def make_llm_client(
    allowlist: frozenset[str], *, timeout: float, proxy: str | None = None
) -> httpx.AsyncClient:
    """LLM client restricted to explicitly allowed HTTPS API hosts; `proxy` = foreign egress."""
    if not allowlist:
        raise ValueError("LLM client requires a non-empty allowlist (fail-closed)")
    return httpx.AsyncClient(
        trust_env=False,
        proxy=proxy,
        timeout=timeout,
        headers={"User-Agent": LLM_USER_AGENT},
        event_hooks={"request": [_allowlist_hook(allowlist, "LLM")]},
    )


@runtime_checkable
class SourceHttpClient(Protocol):
    """Exactly what a plugin uses from its client (an httpx.AsyncClient satisfies it)."""

    def get(self, url: str, **kwargs) -> Awaitable[httpx.Response]: ...

    def post(self, url: str, **kwargs) -> Awaitable[httpx.Response]: ...

    def stream(self, method: str, url: str, **kwargs) -> AbstractAsyncContextManager[httpx.Response]: ...

    async def aclose(self) -> None: ...


def build_client(settings: Settings, descriptor: SourceDescriptor) -> httpx.AsyncClient:
    """The plugin's HTTP client, strictly from its descriptor. The only place that decides routes."""
    if descriptor.transport == "direct":
        return make_direct_client(descriptor.allowlist or None)
    if descriptor.transport == "gov":
        try:
            gov_proxy = normalize_gov_proxy_url(settings.gov_proxy_url)
        except ValueError as exc:
            raise TransportConfigError(f"{descriptor.id}: GOV_PROXY_URL is invalid: {exc}") from exc
        if gov_proxy is None:
            # fail closed: state-adjacent platforms block hosting IPs, and going direct would expose ours
            raise TransportConfigError(f"{descriptor.id}: gov transport needs GOV_PROXY_URL, which is empty")
        # local DNS only for a socks proxy that filters by domain name; an http proxy is fine with names
        local_resolve = gov_proxy is not None and gov_proxy.startswith("socks5")
        return make_ru_client(settings, descriptor.allowlist, proxy=gov_proxy, local_resolve=local_resolve)
    return make_ru_client(settings, descriptor.allowlist)


class RateLimiter:
    """Async token bucket: at most `rate` acquisitions per second, `capacity` burst."""

    def __init__(self, rate: float, capacity: int = 1) -> None:
        if rate <= 0:
            raise ValueError(f"rate must be positive, got {rate}")
        if capacity < 1:
            raise ValueError(f"capacity must be >= 1, got {capacity}")
        self._rate = float(rate)
        self._capacity = float(capacity)
        self._tokens = float(capacity)
        self._updated_at: float | None = None
        self._lock = asyncio.Lock()

    def _refill(self, now: float) -> None:
        if self._updated_at is not None:
            self._tokens = min(self._capacity, self._tokens + (now - self._updated_at) * self._rate)
        self._updated_at = now

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        async with self._lock:
            self._refill(loop.time())
            if self._tokens < 1.0:
                await asyncio.sleep((1.0 - self._tokens) / self._rate)
                self._refill(loop.time())
            self._tokens -= 1.0


_STREAM_CHUNK_SIZE = 65_536


class _RetryableResponse(Exception):
    """Internal marker: a response that must be retried (5xx or an empty 200)."""


class RedirectError(TransportError):
    """A 3xx answer (redirects are never followed here); `location` is the raw Location header."""

    def __init__(self, *args: object, location: str | None = None, read_total: int = 0) -> None:
        super().__init__(*args, read_total=read_total)
        self.location = location


def _classify_status(method: str, url: str, response: httpx.Response, retry_statuses: frozenset[int]) -> None:
    status = response.status_code
    if status == 429:
        raise RateLimitError(f"{method} {url} -> 429")
    if status >= 500 or status in retry_statuses:
        raise _RetryableResponse(f"{method} {url} -> {status}")
    if status >= 400:
        raise TransportError(f"{method} {url} -> {status}")
    if status >= 300:
        # redirects are not followed: passing one through as success would look like parse drift
        location = response.headers.get("location")
        raise RedirectError(f"{method} {url} -> {status} redirect to {location}", location=location)


def _retryer(attempts: int, wait: wait_base | None) -> AsyncRetrying:
    return AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=wait if wait is not None else wait_exponential_jitter(initial=0.5, max=10.0),
        retry=retry_if_exception_type((httpx.TransportError, _RetryableResponse)),
        reraise=True,
    )


async def retrying_get(
    client: SourceHttpClient,
    url: str,
    *,
    limiter: RateLimiter | None = None,
    attempts: int = 4,
    wait: wait_base | None = None,
    **kwargs,
) -> httpx.Response:
    """GET with rate limiting and bounded retries, raising typed errors.

    Retried: httpx transport errors (incl. timeouts), 5xx, 200 with an empty body. Not retried:
    429 -> RateLimitError at once; other 4xx and any 3xx -> TransportError at once. Exhausted
    retries -> TransportError chaining the last failure.
    """

    async def _attempt() -> httpx.Response:
        if limiter is not None:
            await limiter.acquire()
        response = await client.get(url, **kwargs)
        _classify_status("GET", url, response, frozenset())
        if response.status_code == 200 and not response.content:
            raise _RetryableResponse(f"GET {url} -> 200 with empty body")
        return response

    try:
        return await _retryer(attempts, wait)(_attempt)
    except (httpx.TransportError, _RetryableResponse) as exc:
        raise TransportError(f"GET {url} failed after {attempts} attempts: {exc}") from exc


async def retrying_request_capped(
    client: SourceHttpClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    limiter: RateLimiter | None = None,
    attempts: int = 4,
    wait: wait_base | None = None,
    budget_remaining: Callable[[], float] | None = None,
    retry_statuses: frozenset[int] = frozenset(),
    **kwargs,
) -> bytes:
    """Like `retrying_get` but the body is read through a bounded stream.

    A body over `max_bytes` aborts mid-stream with TransportError and is NOT retried.
    `budget_remaining()` returns the caller's seconds left; it becomes each attempt's timeout and a
    non-positive value stops the loop. `retry_statuses` opts specific codes into the retryable
    class for an endpoint known to lie. Non-GET methods only for idempotent query endpoints with
    a replayable body.
    """

    def _left() -> float:
        assert budget_remaining is not None
        left = budget_remaining()
        if left <= 0:
            raise TransportError(f"{method} {url}: budget exhausted ({left:.3f}s left)")
        return left

    async def _attempt() -> bytes:
        request_kwargs = kwargs
        if budget_remaining is not None:
            _left()
        if limiter is not None:
            await limiter.acquire()
        if budget_remaining is not None:
            request_kwargs = {**kwargs, "timeout": _left()}
        async with client.stream(method, url, **request_kwargs) as response:
            _classify_status(method, url, response, retry_statuses)
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes(chunk_size=min(_STREAM_CHUNK_SIZE, max_bytes)):
                total += len(chunk)
                if total > max_bytes:
                    raise TransportError(f"{method} {url} exceeded max_bytes={max_bytes} (read >= {total})")
                chunks.append(chunk)
            body = b"".join(chunks)
            if not body:
                raise _RetryableResponse(f"{method} {url} -> 200 with empty body")
            return body

    try:
        return await _retryer(attempts, wait)(_attempt)
    except (httpx.TransportError, _RetryableResponse) as exc:
        raise TransportError(f"{method} {url} failed after {attempts} attempts: {exc}") from exc


async def retrying_get_capped(
    client: SourceHttpClient,
    url: str,
    *,
    max_bytes: int,
    limiter: RateLimiter | None = None,
    attempts: int = 4,
    wait: wait_base | None = None,
    budget_remaining: Callable[[], float] | None = None,
    retry_statuses: frozenset[int] = frozenset(),
    **kwargs,
) -> bytes:
    """The GET face of `retrying_request_capped`."""
    return await retrying_request_capped(
        client, "GET", url, max_bytes=max_bytes, limiter=limiter, attempts=attempts, wait=wait,
        budget_remaining=budget_remaining, retry_statuses=retry_statuses, **kwargs,
    )


@dataclass(frozen=True)
class DownloadResult:
    written: int
    read_total: int
    content_type: str | None


async def retrying_download_capped(
    client: SourceHttpClient,
    url: str,
    dest: Path,
    *,
    max_bytes: int,
    limiter: RateLimiter | None = None,
    attempts: int = 2,
    wait: wait_base | None = None,
    budget_remaining: Callable[[], float] | None = None,
    **kwargs,
) -> DownloadResult:
    """Stream one file into `dest` (truncated on every attempt), capped at `max_bytes`.

    Redirects are not followed (a 3xx is a loud TransportError). `read_total` counts bytes pulled
    off the wire across all attempts, including abandoned bodies.
    """
    read_total = 0

    def _left() -> float:
        assert budget_remaining is not None
        left = budget_remaining()
        if left <= 0:
            raise TransportError(f"GET {url}: budget exhausted ({left:.3f}s left)", read_total=read_total)
        return left

    async def _attempt() -> DownloadResult:
        nonlocal read_total
        request_kwargs = kwargs
        if budget_remaining is not None:
            _left()
        if limiter is not None:
            await limiter.acquire()
        if budget_remaining is not None:
            request_kwargs = {**kwargs, "timeout": _left()}
        async with client.stream("GET", url, follow_redirects=False, **request_kwargs) as response:
            try:
                _classify_status("GET", url, response, frozenset())
            except RedirectError as exc:
                raise RedirectError(str(exc), location=exc.location, read_total=read_total) from exc
            except TransportError as exc:
                raise TransportError(str(exc), read_total=read_total) from exc
            written = 0
            try:
                with dest.open("wb") as handle:
                    async for chunk in response.aiter_bytes(chunk_size=min(_STREAM_CHUNK_SIZE, max_bytes)):
                        written += len(chunk)
                        if written > max_bytes:
                            raise TransportError(
                                f"GET {url} exceeded max_bytes={max_bytes}",
                                read_total=read_total + response.num_bytes_downloaded,
                            )
                        handle.write(chunk)
            finally:
                read_total += response.num_bytes_downloaded
            if not written:
                raise _RetryableResponse(f"GET {url} -> 200 with empty body")
            return DownloadResult(written=written, read_total=read_total,
                                  content_type=response.headers.get("content-type"))

    try:
        return await _retryer(attempts, wait)(_attempt)
    except (httpx.TransportError, _RetryableResponse) as exc:
        raise TransportError(f"GET {url} failed after {attempts} attempts: {exc}", read_total=read_total) from exc


async def probe_redirect(
    client: SourceHttpClient,
    url: str,
    *,
    limiter: RateLimiter | None = None,
    timeout: float | None = None,
) -> str | None:
    """Absolute target of ONE redirect, or None. The body is never read; no retries."""
    if limiter is not None:
        await limiter.acquire()
    request_kwargs: dict = {"follow_redirects": False}
    if timeout is not None:
        request_kwargs["timeout"] = timeout
    try:
        async with client.stream("GET", url, **request_kwargs) as response:
            if not 300 <= response.status_code < 400:
                return None
            location = response.headers.get("location")
            if not location:
                raise TransportError(f"GET {url} -> {response.status_code} without Location")
            return str(httpx.URL(url).join(location))
    except httpx.TransportError as exc:
        raise TransportError(f"GET {url} redirect probe failed: {exc}") from exc
