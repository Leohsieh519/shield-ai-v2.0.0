"""SSRF 防護：所有對外抓取都要經過這裡（docs/01-architecture.md §6.4）。

- 只允許 http / https。
- 擋私有 / 保留 IP。主機名稱在**連線當下**由 `_GuardedResolver` 檢查解析結果
  （它拋出的 `NetguardError` 會原樣穿過 aiohttp），
  避免先檢查、後連線之間被 DNS rebinding 換成內網位址；IP 字面值 aiohttp 不會經過
  resolver，所以由 `_check_url` 直接檢查。
- 重導手動處理，每一跳都重新檢查。
- 回應大小上限、逾時。
"""

import ipaddress
import socket
from dataclasses import dataclass

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from yarl import URL

MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_S = 15.0
MAX_REDIRECTS = 5

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}


class NetguardError(Exception):
    """請求被擋下。訊息是給使用者看的中文原因，不含內部細節。"""


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str
    """重導之後的最終網址。"""
    status: int
    content_type: str
    body: bytes


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])  # 去掉 IPv6 的 zone id
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _check_url(url: URL) -> None:
    if url.scheme not in ("http", "https"):
        raise NetguardError("只允許 http 與 https 網址")
    host = url.raw_host
    if not host:
        raise NetguardError("網址缺少主機名稱")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return  # 主機名稱：連線時由 resolver 檢查
    if not _is_public(host):
        raise NetguardError("不允許連到內部或保留的網路位址")


class _GuardedResolver(AbstractResolver):
    """解析結果只要有一個不是公開 IP 就拒絕整個主機。"""

    def __init__(self) -> None:
        self._inner = aiohttp.ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        results = await self._inner.resolve(host, port, family)
        if any(not _is_public(result["host"]) for result in results):
            raise NetguardError("不允許連到內部或保留的網路位址")
        return results

    async def close(self) -> None:
        await self._inner.close()


def create_session() -> aiohttp.ClientSession:
    """建立掛好 netguard resolver 的 session；呼叫端負責關閉。"""
    connector = aiohttp.TCPConnector(resolver=_GuardedResolver())
    return aiohttp.ClientSession(connector=connector)


async def fetch(
    session: aiohttp.ClientSession,
    url: str,
    *,
    max_bytes: int = MAX_BYTES,
    timeout_s: float = TIMEOUT_S,
) -> FetchResult:
    """GET 一個外部網址。`session` 必須來自 `create_session()`。"""
    current = URL(url)
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            _check_url(current)
            async with session.get(current, allow_redirects=False, timeout=timeout) as resp:
                location = resp.headers.get("Location")
                if resp.status in _REDIRECT_STATUSES and location:
                    current = current.join(URL(location))
                    continue
                if resp.content_length is not None and resp.content_length > max_bytes:
                    raise NetguardError("回應內容超過大小上限")
                body = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    body += chunk
                    if len(body) > max_bytes:
                        raise NetguardError("回應內容超過大小上限")
                return FetchResult(
                    url=str(current),
                    status=resp.status,
                    content_type=resp.content_type,
                    body=bytes(body),
                )
    except TimeoutError as exc:
        raise NetguardError("連線逾時") from exc
    raise NetguardError("重導次數過多")
