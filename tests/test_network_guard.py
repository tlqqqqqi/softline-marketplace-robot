import socket

import httpx
import pytest


def test_outbound_tcp_is_blocked():
    with pytest.raises(RuntimeError, match="test tried to"):
        socket.create_connection(("93.184.215.14", 443), timeout=1)


def test_dns_for_public_hosts_is_blocked():
    with pytest.raises(RuntimeError, match="test tried to"):
        socket.getaddrinfo("zakupki.gov.ru", 443)


async def test_httpx_live_call_fails_loudly():
    async with httpx.AsyncClient() as client:
        with pytest.raises(Exception) as info:
            await client.get("https://example.com/")
    chain, exc = [], info.value
    while exc is not None:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    assert any(type(e).__name__ == "NetworkBlocked" for e in chain)


def test_loopback_stays_open():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        socket.create_connection(srv.getsockname(), timeout=1).close()
    finally:
        srv.close()
