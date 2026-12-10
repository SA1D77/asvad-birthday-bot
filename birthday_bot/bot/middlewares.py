"""Access-control context and rate limiting for every update."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message, TelegramObject, User

from ..context import AppContext
from ..i18n import t
from ..models import Role

LOG = logging.getLogger(__name__)


class ContextMiddleware(BaseMiddleware):
    """Injects ``ctx``, ``role`` and ``lang`` - resolved fresh for every event."""

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user: User | None = data.get("event_from_user")
        user_id = user.id if user else None
        data["ctx"] = self.ctx
        data["role"] = self.ctx.role(user_id)
        data["lang"] = self.ctx.language(user_id)
        chat = data.get("event_chat")
        if user_id is not None and chat is not None and chat.type == "private" and data["role"].is_admin:
            # A private update proves the bot can message this admin again (see Notifier).
            self.ctx.notifier.mark_reachable(user_id)
        return await handler(event, data)


class RateLimitMiddleware(BaseMiddleware):
    """Sliding-window limit per user for private messages and button presses."""

    def __init__(self, limit: int = 25, window: float = 30.0, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self._monotonic = monotonic
        self._hits: dict[int, deque[float]] = {}
        self._warned: dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user: User | None = data.get("event_from_user")
        if user is None:
            return await handler(event, data)
        now = self._monotonic()
        hits = self._hits.setdefault(user.id, deque())
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            if now - self._warned.get(user.id, 0) > self.window:
                self._warned[user.id] = now
                lang = data.get("lang", "ru")
                if isinstance(event, CallbackQuery):
                    await event.answer(t(lang, "rate_limited"), show_alert=True)
                elif isinstance(event, Message) and event.chat.type == "private":
                    await event.answer(t(lang, "rate_limited"))
            return None
        hits.append(now)
        if len(self._hits) > 10_000:  # bound memory
            self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < self.window}
        return await handler(event, data)


class MenuResetMiddleware(BaseMiddleware):
    """Pressing any main-menu button abandons an unfinished dialog (clean state management)."""

    def __init__(self, menu_labels: set[str]) -> None:
        self.menu_labels = menu_labels

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.text in self.menu_labels:
            state = data.get("state")
            if state is not None:
                await state.clear()
        return await handler(event, data)


class RoleFilter(Filter):
    def __init__(self, minimum: Role) -> None:
        self.minimum = minimum

    async def __call__(self, event: TelegramObject, role: Role) -> bool:
        if self.minimum == Role.OWNER:
            return role == Role.OWNER
        if self.minimum == Role.ADMIN:
            return role.is_admin
        return role != Role.NONE


IsAdmin = RoleFilter(Role.ADMIN)
IsOwner = RoleFilter(Role.OWNER)
