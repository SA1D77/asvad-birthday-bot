"""Bounded, classification-aware retries for Telegram Bot API requests (v2.1.1).

Installed as an aiogram *request middleware* on the bot session, so every request goes through it.

* ``RetryAfter`` (HTTP 429): Telegram explicitly did **not** process the request, so any method may
  be repeated after the server-provided delay - but only if that delay is short; long waits are
  passed to the caller (the delivery scheduler reschedules instead of blocking the bot).
* Network failures and 5xx: retried only for methods that are safe to repeat (reading data,
  downloading files, editing a message to the same content, answering a callback). A request that
  *creates* something (sendMessage, sendPhoto, sendDocument ...) may already have been processed,
  so it is never repeated here: the caller decides (birthday posts become "uncertain").
* At most ``MAX_ATTEMPTS`` attempts with exponential backoff and jitter; never unbounded.

Every failure is counted per category in ``ApiHealth`` for the status screen. No request data
(text, chat ids, tokens) is logged.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    GetChat,
    GetChatMember,
    GetFile,
    GetMe,
)
from aiogram.methods.base import TelegramType

if TYPE_CHECKING:
    from aiogram import Bot
    from aiogram.methods import Response, TelegramMethod

LOG = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
MAX_INLINE_RETRY_AFTER = 5.0  # seconds; longer waits are handed back to the caller
IDEMPOTENT_METHODS: tuple[type[Any], ...] = (
    GetMe,
    GetChat,
    GetChatMember,
    GetFile,
    EditMessageText,
    EditMessageReplyMarkup,
    DeleteMessage,
    AnswerCallbackQuery,
)


class ApiHealth:
    """Recent Telegram API failures by category (in memory; shown on the status screen)."""

    def __init__(self, monotonic: Callable[[], float] = time.monotonic, window: float = 24 * 3600) -> None:
        self._monotonic = monotonic
        self.window = window
        self._events: deque[tuple[float, str]] = deque(maxlen=1000)
        self.last_category = ""
        self.last_at: float | None = None

    def record(self, category: str) -> None:
        now = self._monotonic()
        self._events.append((now, category))
        self.last_category, self.last_at = category, now

    def recent(self) -> dict[str, int]:
        cutoff = self._monotonic() - self.window
        counts: dict[str, int] = {}
        for at, category in self._events:
            if at >= cutoff:
                counts[category] = counts.get(category, 0) + 1
        return counts

    def recently_failing(self, seconds: float = 600) -> bool:
        return self.last_at is not None and self._monotonic() - self.last_at < seconds


def categorize(exc: BaseException) -> str:
    if isinstance(exc, TelegramRetryAfter):
        return "rate_limited"
    if isinstance(exc, TelegramServerError):
        return "server_error"
    if isinstance(exc, TelegramNetworkError):
        text = f"{type(getattr(exc, 'original', None)).__name__} {exc}".lower()
        if "timeout" in text:
            return "timeout"
        if "connector" in text or "dns" in text or "name resolution" in text or "cannot connect" in text:
            return "connect_failed"
        return "network"
    return "other"


class SafeRetryMiddleware(BaseRequestMiddleware):
    def __init__(
        self,
        health: ApiHealth | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> None:
        self.health = health or ApiHealth()
        self._sleep = sleep
        self.max_attempts = max_attempts

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        name = type(method).__name__
        for attempt in range(1, self.max_attempts + 1):
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                self.health.record("rate_limited")
                if attempt >= self.max_attempts or exc.retry_after > MAX_INLINE_RETRY_AFTER:
                    raise
                LOG.warning("Telegram rate limit on %s: retrying in %ss", name, exc.retry_after)
                await self._sleep(float(exc.retry_after))
            except (TelegramNetworkError, TelegramServerError) as exc:
                category = categorize(exc)
                self.health.record(category)
                if not isinstance(method, IDEMPOTENT_METHODS) or attempt >= self.max_attempts:
                    LOG.warning("Telegram %s failed (%s, attempt %s)", name, category, attempt)
                    raise
                delay = min(4.0, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.3)
                LOG.warning("Telegram %s failed (%s), retrying in %.1fs", name, category, delay)
                await self._sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover
