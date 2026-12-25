"""SSRF 防護：所有對外抓取都要經過這裡（docs/01-architecture.md §6.4）。

- 只允許 http / https。
- 擋私有 / 保留 IP。主機名稱在**連線當下**由 `_GuardedResolver` 檢查解析結果
  （它拋出的 `NetguardError` 會原樣穿過 aiohttp），
  避免先檢查、後連線之間被 DNS rebinding 換成內網位址；IP 字面值 aiohttp 不會經過
  resolver，所以由 `_check_url` 直接檢查。
- 重導手動處理，每一跳都重新檢查。
- 回應大小上限、逾時。
- `proxy`（目前只有 NCDR 用，#124）：主機管理員設定的 HTTP proxy 屬於可信設定，
  proxy 本身不做 IP 檢查（它常在內網）。目標主機照樣檢查：每一跳先在本機解析目標主機，
  任何一個位址不是公開 IP 就拒絕。實際連線時由 proxy 解析，本機檢查擋不了 DNS rebinding，
  所以只給固定的目標主機用（呼叫端自己限制主機）。
"""

import asyncio
import ipaddress
import socket
from dataclasses import dataclass

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from yarl import URL

from shield_ai import __version__

MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_S = 15.0
MAX_REDIRECTS = 5
USER_AGENT = (
    f"ShieldAI/{__version__} (bot; https://github.com/Leohsieh519/shield-ai-v2.0.0) "
    f"aiohttp/{aiohttp.__version__}"
)
"""表明自己是誰、怎麼聯絡。沒有附上聯絡方式時，維基百科一律回 403（#623）。"""

ACCEPT_LANGUAGE = "zh-TW,zh;q=0.9,en;q=0.8"
"""有多種語言的網站給繁體中文；沒有這個標頭時，有些網站直接回 403（#626）。"""

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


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
    elif isinstance(ip, ipaddress.IPv6Address) and ip in _NAT64:
        # NAT64 位址的 is_global 是 True，但會被轉送到內嵌的 IPv4，所以檢查那個 IPv4。
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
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
    """建立掛好 netguard resolver 的 session；呼叫端負責關閉。

    session 會長駐、所有使用者共用，所以不保存 Cookie：否則某個使用者的請求拿到的
    Cookie 會被帶到其他人的請求（隱私外洩、session fixation）。
    """
    connector = aiohttp.TCPConnector(resolver=_GuardedResolver())
    return aiohttp.ClientSession(
        connector=connector,
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={"User-Agent": USER_AGENT, "Accept-Language": ACCEPT_LANGUAGE},
    )


async def _check_resolved(url: URL) -> None:
    """走 proxy 時本機不會解析目標主機，這裡先解析一次檢查。"""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(url.raw_host, url.port or 0)
    except OSError as exc:
        raise NetguardError("找不到這個主機") from exc
    if any(not _is_public(str(info[4][0])) for info in infos):
        raise NetguardError("不允許連到內部或保留的網路位址")


async def fetch(
    session: aiohttp.ClientSession,
    url: str,
    *,
    max_bytes: int = MAX_BYTES,
    timeout_s: float = TIMEOUT_S,
    proxy: str | None = None,
) -> FetchResult:
    """GET 一個外部網址。

    `session` 必須來自 `create_session()`；有 `proxy`（`http://[user:pass@]host:port`）時
    改用一般 session，否則 resolver 會擋掉在內網的 proxy。
    `timeout_s` 是整趟（含所有重導）的期限，不是每一跳各自計算。
    """
    current = URL(url)
    try:
        async with asyncio.timeout(timeout_s):
            return await _fetch(session, current, max_bytes, proxy)
    except TimeoutError as exc:
        raise NetguardError("連線逾時") from exc


async def _fetch(
    session: aiohttp.ClientSession, current: URL, max_bytes: int, proxy: str | None
) -> FetchResult:
    for _ in range(MAX_REDIRECTS + 1):
        _check_url(current)
        if proxy is not None:
            await _check_resolved(current)
        # proxy 網址裡的帳密由 aiohttp 轉成 Proxy-Authorization（https 目標走 CONNECT）
        async with session.get(current, allow_redirects=False, proxy=proxy) as resp:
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
    raise NetguardError("重導次數過多")
