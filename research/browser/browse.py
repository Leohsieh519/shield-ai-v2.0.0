"""外面的行程：負責網路（一律走 netguard）、開關裡面的行程、量時間與記憶體（#707 研究用原型）。

用法：uv run python research/browser/browse.py <實驗用 Python> [--engine quickjs|wasm|v8]
      [--dom own|<linkedom.js>] [--save 資料夾] [網頁代號或網址 …]
"""

import argparse
import asyncio
import json
import os
import platform
import re
import resource
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
from sites import SITES
from yarl import URL

from shield_ai.safety import netguard
from shield_ai.tools.builtin.fetch_url import decode_text, read_page

HERE = Path(__file__).resolve().parent
MAX_ONE = 12 * 1024 * 1024
MAX_ALL = 30 * 1024 * 1024
MAX_REQUESTS = 150
HEAP_MB = 160
KILL_MB = 400
PAGE_BUDGET_S = 15.0
PAGE_S = 25.0
UNIT = 1 if platform.system() == "Darwin" else 1024
"""ru_maxrss 的單位：macOS 是 bytes，Linux 是 KB。"""

# 不能連網、不能寫檔、不能開別的程式、讀不到使用者資料夾（只留原型自己的檔案）
SANDBOX = f"""(version 1)(allow default)(deny network*)(deny file-write*)(deny process-fork)
(deny file-read* (subpath "/Users"))(allow file-read* (subpath "{HERE}"))
(allow file-read-metadata)(allow file-write* (literal "/dev/null"))"""


@dataclass
class Net:
    """一個網頁用的網路：Cookie 只在這一頁有效，讀完就丟。"""

    session: aiohttp.ClientSession
    page: str = ""
    count: int = 0
    total: int = 0
    refused: list[str] = field(default_factory=list)

    async def get(self, item: dict) -> dict:
        """照 netguard 的規則送一個請求：每一跳都檢查，超過大小就停。"""
        try:
            if self.count >= MAX_REQUESTS or self.total >= MAX_ALL:
                raise netguard.NetguardError("這一頁的請求太多")
            self.count += 1
            async with asyncio.timeout(12):
                return await self._get(item)
        except (netguard.NetguardError, aiohttp.ClientError, TimeoutError, ValueError) as exc:
            self.refused.append(f"{str(item['url'])[:90]}：{type(exc).__name__} {str(exc)[:60]}")
            return {"error": True}

    async def _get(self, item: dict) -> dict:
        current, method, body = URL(item["url"]), item.get("method", "GET"), item.get("body")
        banned = {
            "host",
            "cookie",
            "user-agent",
            "content-length",
            "connection",
            "origin",
            "referer",
        }
        headers = {k: v for k, v in item.get("headers", {}).items() if k.lower() not in banned}
        if self.page:
            headers["Referer"] = self.page
            if item.get("kind") in ("fetch", "xhr"):
                headers["Origin"] = str(URL(self.page).origin())
        for _ in range(netguard.MAX_REDIRECTS + 1):
            netguard._check_url(current)
            async with self.session.request(
                method, current, headers=headers, data=body, allow_redirects=False
            ) as r:
                where = r.headers.get("Location")
                if r.status in netguard._REDIRECT_STATUSES and where:
                    current = current.join(URL(where))
                    if r.status == 303:
                        method, body = "GET", None
                    continue
                data = bytearray()
                async for chunk in r.content.iter_chunked(65536):
                    data += chunk
                    if len(data) > MAX_ONE:
                        raise netguard.NetguardError("回應太大")
                self.total += len(data)
                return {
                    "status": r.status,
                    "url": str(current),
                    "headers": {k.lower(): v for k, v in r.headers.items() if k != "Set-Cookie"},
                    "body": decode_text(bytes(data)),
                }
        raise netguard.NetguardError("重導次數過多")


async def _rss_mb(pid: int) -> float:
    if platform.system() == "Linux":
        text = Path(f"/proc/{pid}/status").read_text()
        return int(re.search(r"VmRSS:\s+(\d+)", text)[1]) / 1024
    ps = await asyncio.create_subprocess_exec("ps", "-o", "rss=", "-p", str(pid), stdout=-1)
    return int((await ps.communicate())[0] or 0) / 1024


def _own_mb(pid: int) -> float:
    """自己配置、收不回來的記憶體；只有 Linux 看得到。"""
    if platform.system() != "Linux":
        return 0.0
    text = Path(f"/proc/{pid}/status").read_text()
    return int(re.search(r"RssAnon:\s+(\d+)", text)[1]) / 1024


async def browse(
    python: str,
    url: str,
    engine: str = "quickjs",
    dom: str = "own",
    heap: int = HEAP_MB,
    libs: str = "",
) -> dict:
    guarded = netguard.create_session()
    session = aiohttp.ClientSession(
        connector=guarded.connector, connector_owner=False, headers=guarded.headers
    )
    net = Net(session)
    started = time.monotonic()
    command = [python, "-I", "-B", str(HERE / "engine.py"), engine]
    command += ["own" if dom == "own" else "file", str(heap), str(PAGE_BUDGET_S), dom]
    command += [libs] if libs else []
    if platform.system() == "Darwin":
        command = ["/usr/bin/sandbox-exec", "-p", SANDBOX, *command]
    child = await asyncio.create_subprocess_exec(
        *command,
        stdin=-1,
        stdout=-1,
        stderr=-1,
        limit=128 * 1024 * 1024,
        env={"PATH": "/usr/bin:/bin", "TZ": "Asia/Taipei", "LANG": "C.UTF-8"},
        start_new_session=True,
    )
    result: dict = {"failures": [], "html": "", "peak": 0.0}

    async def watch() -> None:
        while child.returncode is None:
            result["peak"] = max(result["peak"], await _rss_mb(child.pid))
            result["own"] = max(result.get("own", 0.0), _own_mb(child.pid))
            if result["peak"] > KILL_MB:
                result["failures"].append(f"超過 {KILL_MB} MB，中止")
                child.kill()
                return
            await asyncio.sleep(0.1)

    def tell(message: dict) -> None:
        child.stdin.write(json.dumps(message).encode() + b"\n")

    async def talk() -> None:
        first = asyncio.create_task(net.get({"url": url}))
        while line := await child.stdout.readline():
            message = json.loads(line)
            if "ready" in message:
                result["idle_mb"] = message["ready"] * UNIT / 1024 / 1024
                result["boot_cpu"] = message["cpu"]
                page = await first
                if page.get("error"):
                    result["failures"].append("網頁抓不到")
                    return
                net.page = page["url"]
                result["status"] = page["status"]
                result["raw"] = page["body"]
                jar = session.cookie_jar.filter_cookies(URL(page["url"]))
                tell(
                    {
                        "html": page["body"],
                        "url": page["url"],
                        "agent": netguard.USER_AGENT,
                        "cookies": [[m.key, m.value] for m in jar.values()],
                    }
                )
            elif "scripts" in message:
                result["last"] = f"載入 {len(message['scripts'])} 個程式：{message['scripts'][:3]}"
                got = await asyncio.gather(*(net.get({"url": u}) for u in message["scripts"]))
                tell(
                    {
                        "sources": {
                            u: g["body"] if g.get("status") == 200 else None
                            for u, g in zip(message["scripts"], got, strict=True)
                        }
                    }
                )
            elif "requests" in message:
                result["last"] = f"送出 {[r['url'][:100] for r in message['requests'][:3]]}"
                got = await asyncio.gather(*(net.get(r) for r in message["requests"]))
                pairs = zip(message["requests"], got, strict=True)
                tell({"replies": [{"id": r["id"], **g} for r, g in pairs]})
                result.setdefault("api", []).extend(
                    f"{r['method']} {r['url'][:140]} → {g.get('status', '失敗')}"
                    for r, g in zip(message["requests"], got, strict=True)
                )
            elif "done" in message:
                done = message["done"]
                result["failures"] += done.pop("failures")
                result.update(done)
                return

    watcher = asyncio.create_task(watch())
    try:
        async with asyncio.timeout(PAGE_S):
            await talk()
    except TimeoutError:
        result["failures"].append(f"超過 {PAGE_S:.0f} 秒，中止")
    finally:
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        said = (await child.stderr.read()).decode("utf-8", "replace")
        await child.wait()
        watcher.cancel()
        await session.close()
        await guarded.close()
    if not result["html"] and said.strip():
        result["failures"].append(said.strip()[-400:])
    result["seconds"] = time.monotonic() - started
    result["peak"] = max(result["peak"], result.get("rss", 0) * UNIT / 1024 / 1024)
    result["net"] = net
    result["before"] = len(read_page(result.pop("raw", "").encode(), url).text)
    result["text"] = read_page(result["html"].encode(), url).text if result["html"] else ""
    return result


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("python")
    parser.add_argument("pages", nargs="*")
    parser.add_argument("--engine", default="quickjs")
    parser.add_argument("--dom", default="own")
    parser.add_argument("--heap", type=int, default=HEAP_MB)
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    for key in args.pages or SITES:
        name, url = SITES.get(key, (key, key))
        key = re.sub(r"\W+", "-", key)
        r = await browse(args.python, url, args.engine, args.dom, args.heap)
        net, info = r["net"], r.get("report", {})
        print(
            f"{name}｜{r['before']} → {len(r['text'])} 字｜{r['seconds']:.1f} 秒｜CPU {r.get('cpu', 0):.1f}"
            f"｜峰值 {r['peak']:.0f} MB（空的 {r.get('idle_mb', 0):.0f}）｜請求 {net.count}、"
            f"{net.total // 1024} KB｜外面 {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * UNIT / 1024 / 1024:.0f} MB｜程式錯誤 {len(info.get('errors', [])) + len(r['failures'])}",
            flush=True,
        )
        if args.save:
            args.save.mkdir(parents=True, exist_ok=True)
            (args.save / f"{key}.txt").write_text(r["text"], "utf-8")
            (args.save / f"{key}.html").write_text(r["html"], "utf-8")
            notes = {
                k: r.get(k) for k in ("failures", "report", "api", "heap_mb", "boot_cpu", "last")
            }
            notes["refused"] = net.refused
            (args.save / f"{key}.json").write_text(
                json.dumps(notes, ensure_ascii=False, indent=1), "utf-8"
            )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
