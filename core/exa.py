"""Exa.ai search client with API key rotation."""

import logging
import random
import time

from exa_py import AsyncExa

logger = logging.getLogger(__name__)


class ExaClient:
    """Client for Exa.ai Search API via exa-py SDK with key rotation."""

    def __init__(self, api_keys: list[str], max_results: int = 10) -> None:
        if not api_keys or not api_keys[0]:
            raise ValueError("At least one EXA_API_KEY must be provided")
        self._clients = [AsyncExa(api_key=k) for k in api_keys]
        self.max_results = max_results

    def _pick_client(self) -> AsyncExa:
        return random.choice(self._clients)

    async def search(self, query: str) -> list[dict]:
        """Search via Exa.ai SDK with highlights.

        Returns list of ``{"title", "url", "content"}``.
        """
        try:
            logger.info("=== EXA QUERY === %s", query)
            client = self._pick_client()
            response = await client.search(
                query,
                type="auto",
                num_results=self.max_results,
                contents={"highlights": True},
            )
            results = response.results
            logger.info("=== EXA RESULTS === count=%d", len(results))
            out = []
            for r in results:
                title = r.title or ""
                url_ = r.url or ""
                highlights = r.highlights or []
                content = " ".join(highlights) if highlights else ""
                logger.info("  result title=%s url=%s highlights=%d", title, url_, len(highlights))
                out.append({"title": title, "url": url_, "content": content})
            return out
        except Exception as e:
            logger.error("Exa search failed: %s", e)
            raise

    async def ping(self) -> float:
        """Measure round-trip latency to Exa API (seconds)."""
        t0 = time.monotonic()
        try:
            await self.search("test")
        except Exception as e:
            logger.warning("Exa ping failed: %s", e)
            raise
        return time.monotonic() - t0
