"""Rate limit retry logic with exponential backoff."""

import asyncio
import logging
import random
from typing import Any, Callable

logger = logging.getLogger(__name__)


class RetryConfig:
    """Retries settings."""
    
    def __init__(
        self,
        max_retries: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
        backoff_factor: float = 2.0,
    ):
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.backoff_factor = backoff_factor


class RetryHelper:
    """Exponential backoff retry helper."""
    
    def __init__(self, config: RetryConfig | None = None):
        self.config = config or RetryConfig()
    
    def _calc_delay(self, attempt: int) -> float:
        delay = min(
            self.config.base_delay * (self.config.backoff_factor ** attempt),
            self.config.max_delay,
        )
        jitter = random.uniform(0, delay * 0.2)
        return delay + jitter
    
    async def execute(
        self,
        func: Callable,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        last_err: Exception | None = None
        
        for attempt in range(self.config.max_retries + 1):
            try:
                if asyncio.iscoroutinefunction(func):
                    return await func(*args, **kwargs)
                return func(*args, **kwargs)
            except Exception as e:
                last_err = e
                logger.warning(
                    f"Attempt {attempt + 1}/{self.config.max_retries + 1} "
                    f"failed: {e}"
                )
                if attempt < self.config.max_retries:
                    delay = self._calc_delay(attempt)
                    logger.info(f"Retrying in {delay:.1f}s...")
                    await asyncio.sleep(delay)
        
        if last_err:
            raise last_err
        raise RuntimeError("Retry exhausted without exception")
