from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.providers.base import ProviderError
from shield_ai.providers.discovery import Discovered, list_models, parse_models


def test_parse_models_converts_prices_and_skips_junk() -> None:
    data = {
        "data": [
            {"id": "z-model"},
            {
                "id": "a/model",
                "name": "A Model",
                "pricing": {"prompt": "0.0000003", "completion": "0.0000012"},
            },
            {"id": "free", "pricing": {"prompt": "x"}},
            {"id": "dynamic", "pricing": {"prompt": "-1", "completion": "-1"}},
            {"name": "沒有 id"},
            "壞掉的項目",
        ]
    }
    assert parse_models(data) == [
        Discovered("a/model", "A Model", pytest.approx(0.3), pytest.approx(1.2)),  # type: ignore[arg-type]
        Discovered("dynamic"),
        Discovered("free"),
        Discovered("z-model"),
    ]


async def _serve(status: int, body: Any) -> tuple[TestServer, list[str]]:
    seen: list[str] = []

    async def models(request: web.Request) -> web.Response:
        seen.append(request.headers.get("Authorization", ""))
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_get("/v1/models", models)
    server = TestServer(app)
    await server.start_server()
    return server, seen


async def test_list_models_sends_key() -> None:
    server, seen = await _serve(200, {"data": [{"id": "deepseek-chat"}]})
    async with aiohttp.ClientSession() as http:
        found = await list_models(http, base_url=str(server.make_url("/v1/")), api_key="sk-1")
    await server.close()
    assert found == [Discovered("deepseek-chat")]
    assert seen == ["Bearer sk-1"]


async def test_list_models_error_has_no_key() -> None:
    server, _ = await _serve(401, {"error": {"message": "bad key sk-1"}})
    async with aiohttp.ClientSession() as http:
        with pytest.raises(ProviderError) as exc:
            await list_models(http, base_url=str(server.make_url("/v1")), api_key="sk-1")
    await server.close()
    assert exc.value.status == 401 and not exc.value.retryable
    assert "sk-1" not in str(exc.value)
