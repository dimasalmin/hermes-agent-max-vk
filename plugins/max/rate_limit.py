"""MAX BotAPI rate-limit constants and retry helpers.

MAX BotAPI imposes a soft per-second send budget per bot (verified by Max team).
Limits below are conservative defaults; the adapter retries on HTTP 429 with
``Retry-After`` honored when the upstream library surfaces it.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import defaultdict, deque
from typing import Awaitable, Callable, TypeVar

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 4000
MAX_ATTACHMENT_SIZE = 50_000_000  # Decimal 50 MB, matching the plugin media cap.
# MAX permits up to 12 image/video media attachments in one message.  Files
# and audio are split by the adapter because the API applies stricter rules to
# those combinations.
MAX_ATTACHMENTS_PER_MESSAGE = 12
MAX_GLOBAL_RPS = 30
MAX_CHAT_RPS = 2
SEND_BUDGET_PER_SEC = MAX_GLOBAL_RPS

RETRY_MAX_ATTEMPTS = 4
RETRY_BACKOFF_BASE = 1.5
RETRY_BACKOFF_CAP = 30.0

# MAX processes large audio/video/file uploads asynchronously after /uploads.
# Progressive schedule totals ~120s across 12 attempts (fast 2s for small media,
# patient for heavy 10 MB - 2 GB audio/video/file server-side processing).
ATTACHMENT_NOT_READY_DELAYS = (2.0, 3.0, 5.0, 8.0, 10.0, 12.0, 15.0, 15.0, 15.0, 15.0, 20.0)
ATTACHMENT_NOT_READY_MAX_ATTEMPTS = len(ATTACHMENT_NOT_READY_DELAYS) + 1


T = TypeVar("T")


class MaxRateLimiter:
    """Enforce the documented global and per-dialog operation windows."""

    def __init__(self) -> None:
        self._global: deque[float] = deque()
        self._per_chat: defaultdict[str, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    @staticmethod
    def _prune(window: deque[float], now: float) -> None:
        cutoff = now - 1.0
        while window and window[0] <= cutoff:
            window.popleft()

    def delay_for(self, chat_id: str, now: float | None = None) -> float:
        current = time.monotonic() if now is None else now
        chat_window = self._per_chat[chat_id]
        self._prune(self._global, current)
        self._prune(chat_window, current)
        delays: list[float] = []
        if len(self._global) >= MAX_GLOBAL_RPS:
            delays.append(max(0.0, self._global[0] + 1.0 - current))
        if len(chat_window) >= MAX_CHAT_RPS:
            delays.append(max(0.0, chat_window[0] + 1.0 - current))
        return max(delays, default=0.0)

    def record(self, chat_id: str, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self._prune(self._global, current)
        chat_window = self._per_chat[chat_id]
        self._prune(chat_window, current)
        self._global.append(current)
        chat_window.append(current)

    async def acquire(self, chat_id: str) -> None:
        async with self._lock:
            while True:
                delay = self.delay_for(chat_id)
                if delay <= 0:
                    self.record(chat_id)
                    return
                await asyncio.sleep(delay)


async def with_backoff(
    fn: Callable[[], Awaitable[T]],
    *,
    is_rate_limit: Callable[[BaseException], bool],
    extract_retry_after: Callable[[BaseException], float | None],
    max_attempts: int = RETRY_MAX_ATTEMPTS,
    attachment_not_ready_attempts: int | None = None,
) -> T:
    """Retry ``fn`` on rate-limit errors with exponential backoff + jitter.

    Non-rate-limit exceptions propagate immediately.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return await fn()
        except BaseException as exc:  # noqa: BLE001 — caller's is_rate_limit decides
            is_not_ready = getattr(exc, "code", None) in {
                "attachment.not.ready",
                "attachment_not_ready",
            }
            budget = (attachment_not_ready_attempts or max_attempts) if is_not_ready else max_attempts
            if not is_rate_limit(exc) or attempt >= budget:
                raise
            wait = extract_retry_after(exc)
            if wait is None:
                if is_not_ready:
                    idx = min(attempt - 1, len(ATTACHMENT_NOT_READY_DELAYS) - 1)
                    wait = ATTACHMENT_NOT_READY_DELAYS[idx]
                else:
                    wait = min(RETRY_BACKOFF_CAP, RETRY_BACKOFF_BASE ** attempt)
            wait += random.uniform(0, 0.5)
            logger.warning(
                "MAX %s on attempt %d/%d; sleeping %.1fs",
                "attachment not ready" if is_not_ready else "rate limit",
                attempt,
                max_attempts,
                wait,
            )
            await asyncio.sleep(wait)
