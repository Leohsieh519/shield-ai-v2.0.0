"""Agnes vision test — base64 non-stream vs base64 + stream (30s apart)."""

import asyncio
import base64
import os
import time
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv
from openai import AsyncOpenAI

load_dotenv()

TEST_IMAGE_URL = "https://cdn.discordapp.com/attachments/1417691555652702309/1522540237291786333/cbs_map.png?ex=6a4ad1d8&is=6a498058&hm=2e67a863dbfb2e835596f358c812c53f72dd4846214d11ed657f2f189556c954&"
MODEL = "agnes-2.0-flash"
PROMPT = "描述這張圖片"
TIMEOUT = 120.0
DELAY = 30


def _pick_key() -> str:
    keys = [k.strip() for k in os.getenv("AGNES_API_KEYS", "").split(",") if k.strip()]
    if not keys:
        raise ValueError("AGNES_API_KEYS not set")
    return keys[0]


async def download_image(url: str) -> tuple[bytes, str, int]:
    async with httpx.AsyncClient() as c:
        r = await c.get(url, follow_redirects=True)
        r.raise_for_status()
        return r.content, "png", len(r.content)


def make_messages(data_uri: str) -> list[dict]:
    return [
        {"role": "system", "content": "你是一個助手。"},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": data_uri}},
                {"type": "text", "text": PROMPT},
            ],
        },
    ]


async def test_nonstream(client: AsyncOpenAI, data_uri: str) -> dict:
    t0 = time.monotonic()
    try:
        resp = await client.chat.completions.create(
            model=MODEL, messages=make_messages(data_uri),
            temperature=0.7, max_tokens=256,
        )
        elapsed = time.monotonic() - t0
        return {"elapsed": elapsed, "error": None}
    except Exception as e:
        elapsed = time.monotonic() - t0
        return {"elapsed": elapsed, "error": str(e)[:200]}


async def test_stream(client: AsyncOpenAI, data_uri: str) -> dict:
    t0 = time.monotonic()
    first_chunk = None
    try:
        stream = await client.chat.completions.create(
            model=MODEL, messages=make_messages(data_uri),
            temperature=0.7, max_tokens=256, stream=True,
        )
        async for _ in stream:
            if first_chunk is None:
                first_chunk = time.monotonic() - t0
        elapsed = time.monotonic() - t0
        return {"first_chunk": first_chunk, "elapsed": elapsed, "error": None}
    except Exception as e:
        elapsed = time.monotonic() - t0
        return {"first_chunk": first_chunk, "elapsed": elapsed, "error": str(e)[:200]}


def ts() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def fmt_time(seconds: float) -> str:
    return f"{seconds:.1f}s"


async def main():
    print(f"\n[{ts()}] === Agnes Vision 測試 ===")
    print(f"[{ts()}] 模型: {MODEL}")
    print(f"[{ts()}] 間隔: {DELAY}s（避免 RPM 限制）")
    print()

    print(f"[{ts()}] 下載測試圖片中...")
    data, ext, size = await download_image(TEST_IMAGE_URL)
    data_uri = f"data:image/{ext};base64,{base64.b64encode(data).decode()}"
    print(f"[{ts()}] 圖片大小: {size:,} bytes")
    print()

    api_key = _pick_key()
    client = AsyncOpenAI(api_key=api_key, base_url="https://apihub.agnes-ai.com/v1", timeout=TIMEOUT)

    # base64, non-stream
    print(f"[{ts()}] 方案 C (base64, 非stream) ... ", end="", flush=True)
    r1 = await test_nonstream(client, data_uri)
    ok = "✓" if r1["error"] is None else "✗"
    print(f" {ok} [{ts()}] {r1['error'] or fmt_time(r1['elapsed'])}")

    # wait
    print(f"[{ts()}] 等待 {DELAY}s ...")
    await asyncio.sleep(DELAY)

    # base64, stream
    print(f"[{ts()}] 方案 D (base64, stream) ... ", end="", flush=True)
    r2 = await test_stream(client, data_uri)
    ok = "✓" if r2["error"] is None else "✗"
    if r2["error"] is None:
        detail = f"首 {fmt_time(r2['first_chunk'])} / 總 {fmt_time(r2['elapsed'])}"
    else:
        detail = r2["error"]
    print(f" {ok} [{ts()}] {detail}")

    # Summary
    print()
    print(f"[{ts()}] === 結果 ===")
    c_t = fmt_time(r1["elapsed"]) if r1["error"] is None else "ERR"
    if r2["error"] is None:
        d_t = f"首{fmt_time(r2['first_chunk'])} / 總{fmt_time(r2['elapsed'])}"
    else:
        d_t = "ERR"
    print(f"  base64, 非stream:  {c_t}")
    print(f"  base64, stream:    {d_t}")
    print()


if __name__ == "__main__":
    asyncio.run(main())
