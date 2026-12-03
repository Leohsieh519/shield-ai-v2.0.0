"""Webpage content fetcher — fetch and convert HTML to plain text."""

import logging

import html2text
import httpx

logger = logging.getLogger(__name__)

FETCH_TIMEOUT = 30
MAX_BODY_BYTES = 524288
CHUNK_SIZE = 4500


async def fetch_webpage(url: str, offset: int = 0, raw: bool = False) -> str:
    """Fetch a webpage and return its text content.

    Args:
        url: The full URL to fetch (must include http:// or https://).
        offset: Character offset to start reading from (default 0).
        raw: Skip html2text conversion (use for code/plain-text files).

    Returns:
        Plain text content (approximately 4500 chars), with a continuation
        hint if there is more content available.
    """
    if not url.startswith(("http://", "https://")):
        return "不支援的網址格式，必須以 http:// 或 https:// 開頭。"

    try:
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()

            body = resp.text[:MAX_BODY_BYTES]

            if raw:
                text = body
            else:
                content_type = resp.headers.get("content-type", "")
                if "text" not in content_type and "html" not in content_type and "json" not in content_type:
                    return f"無法解析此網頁（Content-Type: {content_type}）"
                converter = html2text.HTML2Text()
                converter.body_width = 0
                converter.ignore_links = False
                converter.ignore_images = True
                converter.ignore_emphasis = False
                text = converter.handle(body)
                text = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())

            total = len(text)
            chunk = text[offset:offset + CHUNK_SIZE]

            if total > offset + CHUNK_SIZE:
                next_offset = offset + CHUNK_SIZE
                chunk += f"\n\n---\n[已顯示第{offset + 1}-{offset + len(chunk)}字，全文共約{total}字。如需繼續閱讀，請重新呼叫並設 offset={next_offset}]"
            else:
                chunk += f"\n\n---\n[全文共約{total}字，已全部顯示]"

            return chunk

    except httpx.TimeoutException:
        return "擷取網頁超時，請稍後再試。"
    except httpx.HTTPStatusError as e:
        return f"伺服器回傳錯誤：HTTP {e.response.status_code}"
    except Exception as e:
        logger.error("fetch_webpage failed: url=%s offset=%d err=%s", url, offset, e)
        return f"無法擷取網頁：{e}"
