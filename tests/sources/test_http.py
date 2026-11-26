"""Transport layer: fail-closed allowlist, proxy normalisation, typed errors, retries, client per descriptor."""

import hashlib
import ssl

import httpx
import pytest
import respx
from tenacity import wait_none

from mprobot.config import Settings
from mprobot.sources.base import RateLimitError, SourceDescriptor, TransportError
from mprobot.sources.http import (
    RU_ROOT_CA_PATH,
    RU_SUB_CA_PATH,
    build_client,
    make_direct_client,
    make_ru_client,
    make_ru_ssl_context,
    normalize_gov_proxy_url,
    normalize_ru_proxy_url,
    retrying_get,
    retrying_get_capped,
)

ROOT_PEM_SHA256 = "aa800ef345422d6158c6fafe1c06c429dbda21c3df4bb1ccb45a920ec1111399"
SUB_CA_PEM_SHA256 = "6f9d829c8e6712444fce3624658d8788672849c5d5b7b53fd9cf7e83eac4193e"


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _desc(transport: str, allowlist=frozenset({"etp.example.ru"})) -> SourceDescriptor:
    return SourceDescriptor(
        id="demo", title="Demo", transport=transport, allowlist=allowlist, factory=lambda s, c: None
    )


def test_pinned_ca_files_are_unchanged():
    assert hashlib.sha256(RU_ROOT_CA_PATH.read_bytes()).hexdigest() == ROOT_PEM_SHA256
    assert hashlib.sha256(RU_SUB_CA_PATH.read_bytes()).hexdigest() == SUB_CA_PEM_SHA256
    assert isinstance(make_ru_ssl_context(), ssl.SSLContext)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("socks5://h:1", "socks5h://h:1"), ("socks5h://h:1", "socks5h://h:1")],
)
def test_ru_proxy_is_forced_to_remote_dns(raw, expected):
    assert normalize_ru_proxy_url(raw) == expected


def test_ru_proxy_rejects_http():
    with pytest.raises(ValueError):
        normalize_ru_proxy_url("http://h:1")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("http://u:p@h:3128", "http://u:p@h:3128"), ("socks5h://h:1", "socks5://h:1"), ("", None)],
)
def test_gov_proxy_accepts_http_and_socks(raw, expected):
    assert normalize_gov_proxy_url(raw) == expected


async def test_ru_client_refuses_hosts_outside_allowlist():
    client = make_ru_client(_settings(), frozenset({"etp.example.ru"}))
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("https://other.example.ru/").respond(200, text="x")
        with pytest.raises(RuntimeError, match="allowlist"):
            await client.get("https://other.example.ru/")
        assert not route.called
    await client.aclose()


async def test_ru_client_refuses_plain_http():
    client = make_ru_client(_settings(), frozenset({"etp.example.ru"}))
    with pytest.raises(RuntimeError, match="https"):
        await client.get("http://etp.example.ru/")
    await client.aclose()


async def test_direct_client_with_allowlist_is_fail_closed_too():
    client = make_direct_client(frozenset({"api.example.com"}))
    with pytest.raises(RuntimeError, match="allowlist"):
        await client.get("https://evil.example.com/")
    await client.aclose()


@respx.mock
async def test_retrying_get_retries_5xx_then_succeeds():
    route = respx.get("https://etp.example.ru/list").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, text="ok")]
    )
    async with httpx.AsyncClient() as client:
        resp = await retrying_get(client, "https://etp.example.ru/list", wait=wait_none())
    assert resp.text == "ok" and route.call_count == 2


@respx.mock
async def test_retrying_get_typed_errors():
    respx.get("https://etp.example.ru/429").respond(429)
    respx.get("https://etp.example.ru/404").respond(404)
    respx.get("https://etp.example.ru/down").mock(side_effect=httpx.ConnectError("boom"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(RateLimitError):
            await retrying_get(client, "https://etp.example.ru/429", wait=wait_none())
        with pytest.raises(TransportError):
            await retrying_get(client, "https://etp.example.ru/404", wait=wait_none())
        with pytest.raises(TransportError, match="after 2 attempts"):
            await retrying_get(client, "https://etp.example.ru/down", attempts=2, wait=wait_none())


@respx.mock
async def test_capped_get_aborts_oversized_body():
    respx.get("https://etp.example.ru/big").respond(200, content=b"x" * 5000)
    async with httpx.AsyncClient() as client:
        with pytest.raises(TransportError, match="max_bytes"):
            await retrying_get_capped(client, "https://etp.example.ru/big", max_bytes=1000, wait=wait_none())


async def test_build_client_follows_the_descriptor():
    s = _settings(gov_proxy_url="http://proxy.example:3128")
    gov = build_client(s, _desc("gov"))
    ru = build_client(s, _desc("ru"))
    direct = build_client(s, _desc("direct", frozenset()))
    for client in (gov, ru):
        with pytest.raises(RuntimeError, match="allowlist"):
            await client.get("https://not-allowed.example.ru/")
    assert isinstance(direct, httpx.AsyncClient)
    for client in (gov, ru, direct):
        await client.aclose()


def test_gov_transport_fails_closed_without_proxy():
    from mprobot.sources.base import TransportConfigError

    with pytest.raises(TransportConfigError, match="GOV_PROXY_URL"):
        build_client(_settings(gov_proxy_url=""), _desc("gov"))
