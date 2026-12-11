"""Thin, testable boundary around the Telegram Bot API.

Services talk to a ``TelegramGateway`` instead of aiogram directly. The
gateway translates library exceptions into outcomes the delivery state
machine can reason about:

* ``NotDeliveredError`` - Telegram certainly did not publish the message
  (HTTP 4xx, 429, or the connection could not be opened at all).
* ``AmbiguousDeliveryError`` - the request may or may not have been processed
  (timeout after sending, connection dropped, 5xx). Never retried automatically.
* ``ChatMigratedError`` - group was upgraded to a supergroup.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiohttp import ClientConnectorError

LOG = logging.getLogger(__name__)
REQUEST_TIMEOUT = 30


class NotDeliveredError(Exception):
    def __init__(self, reason: str, *, retryable: bool, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.retry_after = retry_after


class AmbiguousDeliveryError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ChatMigratedError(Exception):
    def __init__(self, new_chat_id: int) -> None:
        super().__init__("chat_migrated")
        self.new_chat_id = new_chat_id


@dataclass(frozen=True)
class GroupCheck:
    """Whether the bot can publish in the corporate group, and why not.

    ``problem`` codes: "" (the bot can post), ``bot_cannot_post``, ``bot_not_member``,
    ``chat_not_found``, ``chat_migrated``, ``api_unavailable``. Administrator rights are not
    required: the bot only publishes messages and never inspects group members.
    """

    can_post: bool
    is_admin: bool
    problem: str = ""
    title: str = ""
    new_chat_id: int | None = None

    @property
    def ok(self) -> bool:
        return self.can_post


class TelegramGateway(Protocol):
    async def send_message(self, chat_id: int, html: str, reply_markup: Any = None) -> int: ...

    async def send_photo(self, chat_id: int, file_id: str, caption_html: str | None) -> int: ...

    async def check_group(self, chat_id: int) -> GroupCheck: ...


class AiogramGateway:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def check_group(self, chat_id: int) -> GroupCheck:
        """Ask Telegram whether the bot is in the group and allowed to post there."""
        try:
            chat = await self.bot.get_chat(chat_id)
            me = await self.bot.get_chat_member(chat_id, self.bot.id)
        except TelegramMigrateToChat as exc:
            return GroupCheck(False, False, "chat_migrated", new_chat_id=exc.migrate_to_chat_id)
        except TelegramBadRequest as exc:
            text = str(exc.message).lower()
            problem = "chat_not_found" if "chat not found" in text else "bot_not_member"
            return GroupCheck(False, False, problem)
        except (TelegramForbiddenError, TelegramUnauthorizedError, TelegramNotFound):
            return GroupCheck(False, False, "bot_not_member")
        except (TelegramRetryAfter, TelegramNetworkError, TelegramServerError):
            return GroupCheck(False, False, "api_unavailable")
        title = chat.title or ""
        status = str(me.status)
        if status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR):
            return GroupCheck(True, True, "", title)
        if status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
            return GroupCheck(False, False, "bot_not_member", title)
        if status == ChatMemberStatus.RESTRICTED:
            can_post = bool(getattr(me, "is_member", False)) and bool(getattr(me, "can_send_messages", False))
        else:  # ordinary member: the group's default permissions apply
            permissions = getattr(chat, "permissions", None)
            can_post = permissions is None or permissions.can_send_messages is not False
        return GroupCheck(can_post, False, "" if can_post else "bot_cannot_post", title)

    @staticmethod
    def make_bot(token: str, health: Any = None) -> Bot:
        from aiogram.client.session.aiohttp import AiohttpSession

        from .telegram_retry import SafeRetryMiddleware

        # Request timeout (seconds) for ordinary API calls; long polling adds its own wait on top.
        session = AiohttpSession(timeout=REQUEST_TIMEOUT)
        session.middleware(SafeRetryMiddleware(health))
        return Bot(
            token,
            session=session,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
        )

    async def send_message(self, chat_id: int, html: str, reply_markup: Any = None) -> int:
        try:
            msg = await self.bot.send_message(chat_id, html, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        except Exception as exc:
            raise _classify_send_error(exc) from None
        return msg.message_id

    async def send_photo(self, chat_id: int, file_id: str, caption_html: str | None) -> int:
        try:
            msg = await self.bot.send_photo(chat_id, file_id, caption=caption_html, parse_mode=ParseMode.HTML)
        except Exception as exc:
            raise _classify_send_error(exc) from None
        return msg.message_id


def _classify_send_error(exc: Exception) -> Exception:
    if isinstance(exc, TelegramMigrateToChat):
        return ChatMigratedError(exc.migrate_to_chat_id)
    if isinstance(exc, TelegramRetryAfter):
        return NotDeliveredError("rate_limited", retryable=True, retry_after=float(exc.retry_after))
    if isinstance(exc, (TelegramForbiddenError, TelegramUnauthorizedError, TelegramNotFound)):
        return NotDeliveredError("forbidden", retryable=False)
    if isinstance(exc, TelegramBadRequest):
        text = str(exc.message).lower()
        if "chat not found" in text:
            return NotDeliveredError("chat_not_found", retryable=False)
        if "not enough rights" in text or "have no rights" in text or "chat_write_forbidden" in text:
            return NotDeliveredError("no_rights", retryable=False)
        if "wrong file" in text or "file identifier" in text:
            return NotDeliveredError("bad_image", retryable=False)
        return NotDeliveredError("bad_request", retryable=False)
    if isinstance(exc, TelegramNetworkError):
        original = getattr(exc, "original", None)
        if isinstance(original, ClientConnectorError):
            # The TCP/TLS connection was never established: the request did not reach Telegram.
            return NotDeliveredError("connect_failed", retryable=True)
        return AmbiguousDeliveryError("network")
    if isinstance(exc, TelegramServerError):
        return AmbiguousDeliveryError("server_error")
    return AmbiguousDeliveryError("unexpected")
