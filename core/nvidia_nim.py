"""NVIDIA NIM moderation client via AsyncOpenAI SDK."""

import json
import logging
import time

from core.ai_client import AIClient

logger = logging.getLogger(__name__)


class NvidiaNIMClient:
    """Content moderation via NVIDIA NIM (Llama Guard)."""

    def __init__(
        self,
        ai_client: AIClient,
        model: str = "nvidia/llama-3.1-nemotron-safety-guard-8b-v3",
    ) -> None:
        self._ai = ai_client
        self.model = model

    async def moderate(self, text: str) -> tuple[bool, dict]:
        """Check *text* for policy violations.

        Returns:
            ``(is_safe, info_dict)`` where *info_dict* contains
            ``user_safety`` (``"safe"`` | ``"unsafe"``) and ``categories``.
        """
        client = self._ai.for_nvidia()
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": text}],
            "temperature": 0.0,
            "max_tokens": 256,
        }

        try:
            resp = await client.chat.completions.create(**payload)
            content = resp.choices[0].message.content.strip().lower()

            logger.info("NIM raw response: %s", content)

            # Some NIM models return plain "safe" / "unsafe" text
            if content in ("safe", "unsafe"):
                is_safe = content == "safe"
                if not is_safe:
                    logger.warning("Moderation violation detected")
                logger.info("NIM result: safe=%s", is_safe)
                return is_safe, {"user_safety": content, "categories": ""}

            # Others return JSON
            try:
                result = json.loads(content)
            except json.JSONDecodeError:
                logger.warning("Failed to parse NIM response: %s", content)
                return True, {"user_safety": "unknown", "categories": ""}

            user_safety = result.get("User Safety", "safe").lower()
            is_safe = user_safety == "safe"
            if not is_safe:
                logger.warning(
                    "Moderation violation: %s", result.get("Safety Categories", "")
                )
            logger.info("NIM result: safe=%s, categories=%s", is_safe, result.get("Safety Categories", ""))
            return is_safe, {
                "user_safety": user_safety,
                "categories": result.get("Safety Categories", ""),
            }
        except Exception as e:
            logger.error("NVIDIA NIM moderation failed: %s", e)
            return True, {"user_safety": "unknown", "categories": ""}

    # ── latency check ──

    async def ping(self) -> float:
        """Measure round-trip latency to NVIDIA NIM API (seconds)."""
        client = self._ai.for_nvidia()
        t0 = time.monotonic()
        try:
            await client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=1,
            )
        except Exception as e:
            logger.warning("NVIDIA NIM ping failed: %s", e)
            raise
        return time.monotonic() - t0
