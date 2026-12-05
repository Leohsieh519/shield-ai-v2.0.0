"""netguard 測試：用本機測試伺服器，不打外部網路。"""

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.safety import netguard
from shield_ai.safety.netguard import NetguardError, create_session, fetch

BLOCKED_IPS = [
    "127.0.0.1",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "0.0.0.0",
    "100.64.0.1",
    "224.0.0.1",
    "[::1]",
    "[::ffff:127.0.0.1]",
    "[fe80::1]",
    "[fc00::1]",
]


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with create_session() as s:
        yield s


@pytest.fixture
def trust_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 127.0.0.1 當成公開位址，才能對本機測試伺服器驗證其他規則。"""
    original = netguard._is_public
    monkeypatch.setattr(netguard, "_is_public", lambda a: a == "127.0.0.1" or original(a))


def _reply(**kwargs: Any) -> Callable[[web.Request], Any]:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(**kwargs)

    return handler


async def _serve(routes: dict[str, Callable[[web.Request], Any]]) -> TestServer:
    app = web.Application()
    for path, handler in routes.items():
        app.router.add_get(path, handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    return server


@pytest.mark.parametrize("url", ["ftp://example.com/a", "file:///etc/passwd", "http:///nohost"])
async def test_rejects_scheme_and_missing_host(session: aiohttp.ClientSession, url: str) -> None:
    with pytest.raises(NetguardError):
        await fetch(session, url)


@pytest.mark.parametrize("host", BLOCKED_IPS)
async def test_rejects_private_ip_literals(session: aiohttp.ClientSession, host: str) -> None:
    with pytest.raises(NetguardError):
        await fetch(session, f"http://{host}/")


async def test_rejects_hostname_resolving_to_loopback(session: aiohttp.ClientSession) -> None:
    server = await _serve({"/": _reply(text="secret")})
    try:
        with pytest.raises(NetguardError):
            await fetch(session, f"http://localhost:{server.port}/")
    finally:
        await server.close()


@pytest.mark.parametrize("private", ["10.0.0.5", "::1", "169.254.169.254"])
async def test_rejects_when_any_resolved_address_is_private(
    monkeypatch: pytest.MonkeyPatch, private: str
) -> None:
    async def fake_resolve(
        self: object, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[dict[str, Any]]:
        return [
            {"hostname": host, "host": addr, "port": port, "family": family, "proto": 0, "flags": 0}
            for addr in ("93.184.216.34", private)
        ]

    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", fake_resolve)
    resolver = netguard._GuardedResolver()
    with pytest.raises(NetguardError):
        await resolver.resolve("rebind.example", 80)
    await resolver.close()


@pytest.mark.usefixtures("trust_loopback")
async def test_fetches_public_url(session: aiohttp.ClientSession) -> None:
    server = await _serve({"/": _reply(text="哈囉", content_type="text/plain")})
    try:
        result = await fetch(session, f"http://127.0.0.1:{server.port}/")
    finally:
        await server.close()
    assert result.status == 200
    assert result.content_type == "text/plain"
    assert result.body.decode() == "哈囉"


@pytest.mark.usefixtures("trust_loopback")
async def test_follows_redirect_and_reports_final_url(session: aiohttp.ClientSession) -> None:
    async def hop(_: web.Request) -> web.Response:
        raise web.HTTPFound("/end")

    server = await _serve({"/start": hop, "/end": _reply(text="ok")})
    try:
        result = await fetch(session, f"http://127.0.0.1:{server.port}/start")
    finally:
        await server.close()
    assert result.url.endswith("/end")
    assert result.body == b"ok"


@pytest.mark.usefixtures("trust_loopback")
@pytest.mark.parametrize(
    "target", ["http://192.168.1.1/admin", "http://169.254.169.254/latest", "file:///etc/passwd"]
)
async def test_rejects_redirect_to_internal(session: aiohttp.ClientSession, target: str) -> None:
    async def hop(_: web.Request) -> web.Response:
        raise web.HTTPFound(target)

    server = await _serve({"/": hop})
    try:
        with pytest.raises(NetguardError):
            await fetch(session, f"http://127.0.0.1:{server.port}/")
    finally:
        await server.close()


@pytest.mark.usefixtures("trust_loopback")
async def test_rejects_too_many_redirects(session: aiohttp.ClientSession) -> None:
    async def loop(_: web.Request) -> web.Response:
        raise web.HTTPFound("/")

    server = await _serve({"/": loop})
    try:
        with pytest.raises(NetguardError, match="重導"):
            await fetch(session, f"http://127.0.0.1:{server.port}/")
    finally:
        await server.close()


@pytest.mark.usefixtures("trust_loopback")
async def test_rejects_large_content_length(session: aiohttp.ClientSession) -> None:
    server = await _serve({"/": _reply(body=b"x" * 2000)})
    try:
        with pytest.raises(NetguardError, match="大小"):
            await fetch(session, f"http://127.0.0.1:{server.port}/", max_bytes=1000)
    finally:
        await server.close()


@pytest.mark.usefixtures("trust_loopback")
async def test_rejects_large_streamed_body(session: aiohttp.ClientSession) -> None:
    async def stream(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()  # chunked，沒有 Content-Length
        await resp.prepare(request)
        for _ in range(10):
            await resp.write(b"x" * 500)
        await resp.write_eof()
        return resp

    server = await _serve({"/": stream})
    try:
        with pytest.raises(NetguardError, match="大小"):
            await fetch(session, f"http://127.0.0.1:{server.port}/", max_bytes=1000)
    finally:
        await server.close()


@pytest.mark.usefixtures("trust_loopback")
async def test_rejects_timeout(session: aiohttp.ClientSession) -> None:
    async def slow(_: web.Request) -> web.Response:
        await asyncio.sleep(2)
        return web.Response(text="late")

    server = await _serve({"/": slow})
    try:
        with pytest.raises(NetguardError, match="逾時"):
            await fetch(session, f"http://127.0.0.1:{server.port}/", timeout_s=0.2)
    finally:
        await server.close()
