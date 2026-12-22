"""🔍 探索：呼叫供應商的 `/models` 列出可加入的模型（05 §2、#65 決定提前到 P1）。

`/models` 只給模型清單；價格、角色、啟用狀態還是存在 DB。有些供應商（例如 OpenRouter）
會附上每個 token 的價格，這裡換算成每百萬 token，給 `/admin` 預先填好。
"""

from dataclasses import dataclass
from typing import Any

import aiohttp

from shield_ai.providers.base import ProviderError

PER_MILLION = 1_000_000


@dataclass(frozen=True, slots=True)
class Discovered:
    model_id: str
    name: str | None = None
    price_in: float | None = None
    """每百萬 token（USD）；供應商沒有回價格時是 None。"""
    price_out: float | None = None


def _per_million(value: Any) -> float | None:
    try:
        price = float(value) * PER_MILLION
    except (TypeError, ValueError):
        return None
    # OpenRouter 用 -1 表示浮動計價（例如 openrouter/auto），沒有固定價格
    return price if price >= 0 else None


def parse_models(data: dict[str, Any]) -> list[Discovered]:
    found = []
    for item in data.get("data") or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        pricing = item.get("pricing") or {}
        found.append(
            Discovered(
                model_id=item["id"],
                name=item.get("name") if isinstance(item.get("name"), str) else None,
                price_in=_per_million(pricing.get("prompt")),
                price_out=_per_million(pricing.get("completion")),
            )
        )
    return sorted(found, key=lambda d: d.model_id)


def parse_gemini_models(data: dict[str, Any]) -> list[Discovered]:
    """Gemini 的 `models.list`：只留能 `generateContent` 的模型，ID 去掉 `models/` 前綴。"""
    found = []
    for item in data.get("models") or []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        if "generateContent" not in (item.get("supportedGenerationMethods") or []):
            continue
        name = item.get("displayName")
        found.append(
            Discovered(
                model_id=item["name"].removeprefix("models/"),
                name=name if isinstance(name, str) else None,
            )
        )
    return sorted(found, key=lambda d: d.model_id)


async def _get_json(
    http: aiohttp.ClientSession, url: str, headers: dict[str, str], timeout_s: float
) -> dict[str, Any]:
    """失敗時丟 `ProviderError`（訊息不含金鑰）。"""
    try:
        async with http.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_s)
        ) as resp:
            if resp.status != 200:
                raise ProviderError(
                    f"供應商回應 HTTP {resp.status}",
                    status=resp.status,
                    retryable=resp.status == 429 or resp.status >= 500,
                )
            data = await resp.json(content_type=None)
    except TimeoutError as exc:
        raise ProviderError("供應商回應逾時", retryable=True) from exc
    except (aiohttp.ClientError, ValueError) as exc:
        raise ProviderError(f"無法取得模型清單（{type(exc).__name__}）", retryable=True) from exc
    return data if isinstance(data, dict) else {}


async def list_models(
    http: aiohttp.ClientSession, *, base_url: str, api_key: str, timeout_s: float = 15
) -> list[Discovered]:
    """OpenAI 相容的 `GET {base_url}/models`。"""
    url = base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    return parse_models(await _get_json(http, url, headers, timeout_s))


async def list_gemini_models(
    http: aiohttp.ClientSession, *, base_url: str, api_key: str, timeout_s: float = 15
) -> list[Discovered]:
    """Gemini 的 `GET {base_url}/models`；一頁最多 1000 個，一次取完。金鑰放 header 不放 URL。"""
    url = base_url.rstrip("/") + "/models?pageSize=1000"
    headers = {"x-goog-api-key": api_key}
    return parse_gemini_models(await _get_json(http, url, headers, timeout_s))
