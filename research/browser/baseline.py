"""現在的 fetch_url 讀得到多少：uv run python research/browser/baseline.py <存原始檔的資料夾>"""

import asyncio
import re
import sys
import time
from pathlib import Path

from sites import SITES

from shield_ai.safety import netguard
from shield_ai.tools.builtin.fetch_url import read_page


async def main(folder: Path) -> None:
    session = netguard.create_session()

    async def one(key: str, name: str, url: str) -> str:
        started = time.monotonic()
        try:
            got = await netguard.fetch(session, url, max_bytes=8 * 1024 * 1024)
        except Exception as exc:
            return f"{key}｜{name}｜{type(exc).__name__}：{exc}"
        seconds = time.monotonic() - started
        (folder / f"{key}.html").write_bytes(got.body)
        text = read_page(got.body, got.url).text
        (folder / f"{key}.txt").write_text(text, "utf-8")
        html = got.body.decode("utf-8", "replace")
        scripts = re.findall(r"<script\b[^>]*>", html)
        modules = sum("module" in tag for tag in scripts)
        return (
            f"{key}｜{name}｜HTTP {got.status}｜{seconds:.1f} 秒｜原始檔 {len(got.body) // 1024} KB"
            f"｜{len(text)} 字｜程式 {len(scripts)}（外部 {sum('src=' in t for t in scripts)}、"
            f"模組 {modules}）"
        )

    try:
        for line in await asyncio.gather(*(one(k, n, u) for k, (n, u) in SITES.items())):
            print(line)
    finally:
        await session.close()


asyncio.run(main(Path(sys.argv[1])))
