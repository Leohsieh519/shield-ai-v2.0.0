"""Agnes AI client — text chat & image generation via AsyncOpenAI SDK."""

import base64
import json
import logging
import time
from io import BytesIO
from pathlib import Path

import httpx

from core.ai_client import AIClient

logger = logging.getLogger(__name__)


class AgnesClient:
    """Wraps the Agnes AI API (OpenAI-compatible) for chat and images."""

    def __init__(
        self,
        ai_client: AIClient,
        text_model: str = "agnes-2.0-flash",
        image_model: str = "agnes-image-2.1-flash",
    ) -> None:
        self._ai = ai_client
        self.text_model = text_model
        self.image_model = image_model

    # ── Chat / Vision ──

    async def chat_completion(
        self,
        user_message: str,
        images: list[str] | None = None,
        system_prompt: str | None = None,
        extra_params: dict | None = None,
        extra_messages: list[dict] | None = None,
        history: list[dict] | None = None,
    ) -> tuple[str, list | None]:
        """Send a chat (or vision) completion request.

        *images* are public URLs passed as ``image_url`` content blocks.
        *extra_params* can carry ``tools``, ``tool_choice``,
        ``chat_template_kwargs``, ``temperature`` etc.
        *extra_messages* are additional messages appended after the user
        message (e.g. assistant tool_call + tool result for multi-turn).
        *history* is a list of previous user/assistant messages inserted
        between system and current user message.

        Returns ``(content, tool_calls)`` — one of them may be ``None``.
        """
        client = self._ai.for_agnes()
        messages: list[dict] = []

        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        if history:
            messages.extend(history)

        if images:
            content: list[dict] = []
            async with httpx.AsyncClient() as hc:
                for url_or_data in images:
                    if url_or_data.startswith("data:"):
                        data_uri = url_or_data
                        logger.info("Vision: using cached data_uri (len=%d)", len(data_uri))
                    else:
                        logger.info("Vision: downloading from URL...")
                        resp = await hc.get(url_or_data, follow_redirects=True)
                        resp.raise_for_status()
                        ctype = resp.headers.get("content-type", "image/png")
                        b64 = base64.b64encode(resp.content).decode()
                        data_uri = f"data:{ctype};base64,{b64}"
                        logger.info("Vision: downloaded %d bytes, type=%s", resp.headers.get("content-length", "?"), ctype)
                    content.append({
                        "type": "image_url",
                        "image_url": {"url": data_uri},
                    })
            content.append({"type": "text", "text": user_message})
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": "user", "content": user_message})

        if extra_messages:
            messages.extend(extra_messages)

        kwargs = {
            "model": self.text_model,
            "messages": messages,
        }
        if extra_params:
            kwargs.update(extra_params)

        try:
            for i, m in enumerate(messages):
                role = m["role"]
                if role == "system":
                    logger.info("  msg[%d] system (%d chars)", i, len(m.get("content", "")))
                elif role == "user":
                    c = m.get("content", "")
                    if isinstance(c, list):
                        logger.info("  msg[%d] user vision (%d blocks)", i, len(c))
                    else:
                        logger.info("  msg[%d] user (%d chars): %s", i, len(c), str(c)[:200])
                elif role == "assistant":
                    if "tool_calls" in m:
                        names = [tc["function"]["name"] for tc in m["tool_calls"]]
                        logger.info("  msg[%d] assistant tool_calls=%s", i, names)
                    else:
                        logger.info("  msg[%d] assistant (%d chars)", i, len(m.get("content", "")))
                elif role == "tool":
                    logger.info("  msg[%d] tool (%d chars)", i, len(m.get("content", "")))

            resp = await client.chat.completions.create(**kwargs)
            msg = resp.choices[0].message
            has_tools = bool(msg.tool_calls)
            if has_tools:
                names = [tc.function.name for tc in msg.tool_calls]
                logger.info("Agnes → tool_calls: %s", names)
            else:
                preview = (msg.content or "")[:200]
                logger.info("Agnes → content (%d chars): %s", len(msg.content or ""), preview)
            return msg.content or "", msg.tool_calls
        except Exception as e:
            logger.error(f"Agnes chat completion failed: {e}")
            raise

    # ── Image generation (text-to-image & image-to-image) ──

    async def generate_image(
        self,
        prompt: str,
        size: str = "1920x1080",
        source_image_url: str | None = None,
    ) -> BytesIO:
        """Generate (or edit) an image.

        When *source_image_url* is provided the API performs image-to-image
        editing while preserving original composition.
        Returns in-memory PNG bytes.

        Note: uses httpx directly because the Agnes API requires
        ``extra_body`` as a top-level key (non-OpenAI-standard).
        """
        import time as time_mod
        import httpx
        t0 = time_mod.monotonic()

        api_key = self._ai._pick_agnes_key()
        base = self._ai._agnes_base

        logger.info("Generate image: prompt_len=%d size=%s has_source=%s",
                     len(prompt), size, bool(source_image_url))

        body: dict = {
            "model": self.image_model,
            "prompt": prompt,
            "size": size,
            "extra_body": {
                "response_format": "url",
            },
        }
        if source_image_url:
            if source_image_url.startswith("data:"):
                logger.info("Source image: using cached data_uri (len=%d)", len(source_image_url))
                body["extra_body"]["image"] = [source_image_url]
            else:
                logger.info("Source image: downloading from external URL...")
                async with httpx.AsyncClient() as hc:
                    resp = await hc.get(source_image_url, follow_redirects=True)
                    resp.raise_for_status()
                    ctype = resp.headers.get("content-type", "image/png")
                    b64 = base64.b64encode(resp.content).decode()
                    body["extra_body"]["image"] = [f"data:{ctype};base64,{b64}"]
                    logger.info("Source image: downloaded %s bytes, type=%s",
                                resp.headers.get("content-length", "?"), ctype)

        try:
            async with httpx.AsyncClient() as hc:
                logger.info("Image API: POST /v1/images/generations ...")
                resp = await hc.post(
                    f"{base}/images/generations",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    timeout=120.0,
                )
                t1 = time_mod.monotonic()
                resp.raise_for_status()
                data = resp.json()
                image_url = data["data"][0]["url"]
                if not image_url:
                    raise RuntimeError("Image generation returned no URL")
                logger.info("Image API: responded in %.1fs, status=%d", t1 - t0, resp.status_code)
                logger.info("Output: downloading from URL (requested %s)", size)
                img_resp = await hc.get(image_url)
                img_resp.raise_for_status()
                img_bytes = img_resp.content
                t2 = time_mod.monotonic()
                if not img_bytes:
                    raise RuntimeError("Empty image from Agnes API")
                logger.info("Output: downloaded %d bytes in %.1fs", len(img_bytes), t2 - t1)
                MAX_DISCORD = 8 * 1024 * 1024
                if len(img_bytes) > MAX_DISCORD:
                    logger.info("Output exceeds 8MB, returning URL instead of bytes")
                    return image_url
                return BytesIO(img_bytes)
        except Exception as e:
            elapsed = time_mod.monotonic() - t0
            logger.error("Image generation failed after %.1fs: %s", elapsed, e)
            raise

    # ── latency check ──

    async def ping(self) -> float:
        """Measure round-trip latency to Agnes API (seconds)."""
        client = self._ai.for_agnes()
        t0 = time.monotonic()
        try:
            await client.chat.completions.create(
                model=self.text_model,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=1,
            )
        except Exception as e:
            logger.warning("Agnes ping failed: %s", e)
            raise
        return time.monotonic() - t0
