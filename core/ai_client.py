"""Shared AsyncOpenAI factory for all OpenAI-compatible API providers."""

import random
from openai import AsyncOpenAI


class AIClient:
    """Creates properly configured AsyncOpenAI instances per provider.

    Agnes endpoints support key rotation (randomly picked per request).
    NVIDIA NIM uses a single key.
    """

    def __init__(
        self,
        agnes_api_keys: list[str],
        nvidia_api_key: str,
        agnes_base_url: str = "https://apihub.agnes-ai.com/v1",
        nvidia_base_url: str = "https://integrate.api.nvidia.com/v1",
    ) -> None:
        if not agnes_api_keys or not agnes_api_keys[0]:
            raise ValueError("At least one AGNES_API_KEYS must be provided")
        self._agnes_keys = agnes_api_keys
        self._nvidia_key = nvidia_api_key
        self._agnes_base = agnes_base_url.rstrip("/")
        self._nvidia_base = nvidia_base_url.rstrip("/")

    def _pick_agnes_key(self) -> str:
        return random.choice(self._agnes_keys)

    def for_agnes(self) -> AsyncOpenAI:
        """Create an AsyncOpenAI client targeting the Agnes API."""
        return AsyncOpenAI(
            api_key=self._pick_agnes_key(),
            base_url=self._agnes_base,
            timeout=600.0,
            max_retries=0,
        )

    def for_nvidia(self) -> AsyncOpenAI:
        """Create an AsyncOpenAI client targeting NVIDIA NIM."""
        return AsyncOpenAI(
            api_key=self._nvidia_key,
            base_url=self._nvidia_base,
            timeout=15.0,
            max_retries=0,
        )
