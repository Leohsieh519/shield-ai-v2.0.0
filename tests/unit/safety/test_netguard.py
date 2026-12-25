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
    "[64:ff9b::7f00:1]",  # NAT64 包著 127.0.0.1
    "[64:ff9b::a9fe:a9fe]",  # NAT64 包著 169.254.169.254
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


async def test_nat64_of_public_ipv4_is_allowed() -> None:
    assert netguard._is_public("64:ff9b::5db8:d822")  # 93.184.216.34


@pytest.mark.usefixtures("trust_loopback")
async def test_does_not_share_cookies_between_requests(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 用主機名稱（fake resolver 導到本機）：aiohttp 預設不保存 IP 位址的 Cookie，
    # 直接打 IP 測不出來。
    async def to_loopback(
        self: object, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[dict[str, Any]]:
        return [
            {"hostname": host, "host": "127.0.0.1", "port": port, "family": family}
            | {"proto": 0, "flags": 0}
        ]

    monkeypatch.setattr(aiohttp.ThreadedResolver, "resolve", to_loopback)

    async def set_cookie(_: web.Request) -> web.Response:
        resp = web.Response(text="set")
        resp.set_cookie("sid", "userA-secret")
        return resp

    async def echo(request: web.Request) -> web.Response:
        return web.Response(text=request.headers.get("Cookie", ""))

    server = await _serve({"/set": set_cookie, "/echo": echo})
    try:
        await fetch(session, f"http://site.example:{server.port}/set")
        result = await fetch(session, f"http://site.example:{server.port}/echo")
    finally:
        await server.close()
    assert result.body == b""


@pytest.mark.usefixtures("trust_loopback")
async def test_timeout_covers_all_redirects(session: aiohttp.ClientSession) -> None:
    # 每一跳 0.15 秒，單跳都在 0.4 秒內，但整趟超過 0.4 秒。
    async def slow_hop(request: web.Request) -> web.Response:
        await asyncio.sleep(0.15)
        step = int(request.query.get("n", "0"))
        if step < 4:
            raise web.HTTPFound(f"/?n={step + 1}")
        return web.Response(text="done")

    server = await _serve({"/": slow_hop})
    try:
        with pytest.raises(NetguardError, match="逾時"):
            await fetch(session, f"http://127.0.0.1:{server.port}/", timeout_s=0.4)
    finally:
        await server.close()


async def test_proxy_skips_proxy_check_but_checks_target() -> None:
    # proxy 是管理員設定的可信設定（常在內網），不做 IP 檢查；目標主機照樣檢查（#124）
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(str(request.url))
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    proxy = TestServer(app, host="127.0.0.1")
    await proxy.start_server()
    try:
        async with aiohttp.ClientSession() as http:
            proxy_url = f"http://127.0.0.1:{proxy.port}"
            result = await fetch(http, "http://8.8.8.8/x", proxy=proxy_url)
            assert result.body == b"ok"
            with pytest.raises(NetguardError):
                await fetch(http, "http://10.0.0.1/x", proxy=proxy_url)
            with pytest.raises(NetguardError):
                await fetch(http, "http://localhost/x", proxy=proxy_url)
    finally:
        await proxy.close()
    assert seen == ["http://8.8.8.8/x"]


async def test_requests_say_who_they_are(
    session: aiohttp.ClientSession, trust_loopback: None
) -> None:
    """沒有名稱與聯絡方式時，維基百科一律回 403（#623）。"""

    async def echo(request: web.Request) -> web.Response:
        return web.Response(
            text=f"{request.headers['User-Agent']}\n{request.headers['Accept-Language']}"
        )

    server = await _serve({"/": echo})
    try:
        agent = (await fetch(session, str(server.make_url("/")))).body.decode()
    finally:
        await server.close()
    assert agent.startswith("ShieldAI/") and "https://github.com/" in agent
    assert agent.endswith("\nzh-TW,zh;q=0.9,en;q=0.8")  # 沒有時有些網站也回 403（#626）
