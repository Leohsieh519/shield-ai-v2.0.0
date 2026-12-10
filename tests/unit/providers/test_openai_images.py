"""生圖適配器（#125）：本機 fake server 回放 Agnes 的 `/images/generations`，不打真實 API。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.providers.adapters.openai_images import SIZE, OpenAIImagesProvider
from shield_ai.providers.base import ProviderError
from shield_ai.providers.keypool import KeyPool, PooledImageProvider

KEY = "fake-test-key"  # 測試用的假金鑰；gitleaks:allow
URL = "https://cdn.example.com/a.png"
SEEN = web.AppKey("seen", list[tuple[dict[str, str], Any]])
Respond = Callable[[], web.Response]


@pytest.fixture
async def serve() -> AsyncIterator[Callable[[Respond], Awaitable[tuple[Any, Any]]]]:
    servers: list[TestServer] = []
    sessions: list[aiohttp.ClientSession] = []

    async def start(respond: Respond) -> tuple[OpenAIImagesProvider, Any]:
        async def handler(request: web.Request) -> web.Response:
            request.app[SEEN].append((dict(request.headers), await request.json()))
            return respond()

        app = web.Application()
        app[SEEN] = []
        app.router.add_post("/v1/images/generations", handler)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        servers.append(server)
        session = aiohttp.ClientSession()
        sessions.append(session)
        base = f"http://127.0.0.1:{server.port}/v1"
        provider = OpenAIImagesProvider(
            session, base_url=base, api_key=KEY, model="agnes-image-2.1-flash"
        )
        return provider, app[SEEN]

    yield start
    for s in sessions:
        await s.close()
    for srv in servers:
        await srv.close()


def ok() -> web.Response:
    return web.json_response({"created": 1, "data": [{"url": URL}]})


async def test_generate_returns_url(serve: Any) -> None:
    provider, seen = await serve(ok)
    assert await provider.generate("一隻貓") == URL
    headers, body = seen[0]
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert body == {
        "model": "agnes-image-2.1-flash",
        "prompt": "一隻貓",
        "size": SIZE,
        "extra_body": {"response_format": "url"},
    }


async def test_edit_puts_source_in_extra_body(serve: Any) -> None:
    provider, seen = await serve(ok)
    source = "data:image/png;base64,AAAA"
    assert await provider.generate("改成夜景", image=source) == URL
    _, body = seen[0]
    assert body["extra_body"] == {"response_format": "url", "image": [source]}
    assert "size" not in body  # 沿用原圖尺寸


@pytest.mark.parametrize(("status", "retryable"), [(429, True), (500, True), (400, False)])
async def test_http_errors(serve: Any, status: int, retryable: bool) -> None:
    provider, _ = await serve(lambda: web.json_response({"error": {"code": "bad"}}, status=status))
    with pytest.raises(ProviderError) as info:
        await provider.generate("x")
    assert info.value.status == status and info.value.retryable is retryable
    assert KEY not in str(info.value)


@pytest.mark.parametrize(
    "payload", [{"data": []}, {"data": [{"b64_json": "AAAA"}]}, {"data": [{"url": "file:///x"}]}]
)
async def test_missing_url(serve: Any, payload: dict[str, Any]) -> None:
    provider, _ = await serve(lambda: web.json_response(payload))
    with pytest.raises(ProviderError, match="沒有回傳圖片網址"):
        await provider.generate("x")


class Keyed:
    def __init__(self, key: str, errors: dict[str, int]) -> None:
        self.key, self.errors = key, errors

    async def generate(self, prompt: str, *, image: str | None = None) -> str:
        if self.key in self.errors:
            raise ProviderError("x", status=self.errors[self.key], retryable=True)
        return f"https://img/{self.key}"


async def test_pooled_retries_next_key_on_429() -> None:
    pool = KeyPool(["a", "b"])
    pooled = PooledImageProvider(pool, lambda key: Keyed(key, {"a": 429}))
    assert await pooled.generate("x") == "https://img/b"
    # a 在冷卻：下一次直接用 b
    assert await pooled.generate("x") == "https://img/b"


async def test_pooled_raises_other_errors_and_runs_out() -> None:
    with pytest.raises(ProviderError) as info:
        await PooledImageProvider(KeyPool(["a"]), lambda k: Keyed(k, {"a": 400})).generate("x")
    assert info.value.status == 400
    with pytest.raises(ProviderError, match="沒有可用的金鑰"):
        await PooledImageProvider(KeyPool(["a"]), lambda k: Keyed(k, {"a": 401})).generate("x")
