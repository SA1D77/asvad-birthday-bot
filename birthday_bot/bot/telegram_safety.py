"""Telegram API failure handling for the admin interface (v2.1.1).

Principles
----------
* A business operation (import, reset, settings change) and the message reporting it are
  separate. Once the database transaction is committed the operation *has happened*: a failure
  to edit or send the confirmation is logged and reported as such, never as a failed operation,
  and the operation is never executed again because of it.
* Only requests that are safe to repeat are retried here (file download, reading metadata).
  Publishing a congratulation is never retried blindly: see ``services.delivery``.
"""

from __future__ import annotations

import asyncio
import io
import logging
import random

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import CallbackQuery, Document, Message

from ..i18n import t
from .ui import show

LOG = logging.getLogger(__name__)

TRANSIENT_ERRORS = (TelegramNetworkError, TelegramServerError, TelegramRetryAfter, asyncio.TimeoutError)
DOWNLOAD_ATTEMPTS = 3
MAX_RETRY_AFTER = 30.0

# "Bad Request" texts that only mean the callback/message is old - harmless, nothing to report.
EXPIRED_HINTS = (
    "query is too old",
    "query id is invalid",
    "message is not modified",
    "message to edit not found",
    "message to delete not found",
)


def is_transient(exc: BaseException) -> bool:
    return isinstance(exc, TRANSIENT_ERRORS)


def is_expired_interaction(exc: BaseException) -> bool:
    return isinstance(exc, TelegramBadRequest) and any(h in str(exc.message).lower() for h in EXPIRED_HINTS)


def error_category(exc: BaseException) -> str:
    """Stable category name for logs and diagnostics (never contains request data)."""
    if isinstance(exc, TelegramRetryAfter):
        return "rate_limited"
    if isinstance(exc, TelegramServerError):
        return "server_error"
    if isinstance(exc, (TelegramNetworkError, asyncio.TimeoutError)):
        original = getattr(exc, "original", None)
        name = type(original).__name__.lower() if original is not None else ""
        if "timeout" in name or isinstance(exc, asyncio.TimeoutError) or "timeout" in str(exc).lower():
            return "timeout"
        if "connector" in name or "dns" in name or "gaierror" in name:
            return "connect_failed"
        return "network"
    if is_expired_interaction(exc):
        return "expired_interaction"
    if isinstance(exc, TelegramBadRequest):
        return "bad_request"
    return "unexpected"


async def backoff(attempt: int, retry_after: float | None = None) -> None:
    """Exponential backoff with jitter, honouring Telegram's ``retry_after`` when given."""
    delay = retry_after if retry_after is not None else min(8.0, 0.5 * (2**attempt)) + random.uniform(0, 0.5)
    await asyncio.sleep(delay)


async def download_with_retry(bot: Bot, document: Document, attempts: int = DOWNLOAD_ATTEMPTS) -> bytes:
    """Download an uploaded file. Safe to repeat: downloading has no side effects."""
    last: BaseException | None = None
    for attempt in range(attempts):
        buffer = io.BytesIO()
        try:
            await bot.download(document, destination=buffer, timeout=60)
            return buffer.getvalue()
        except TelegramRetryAfter as exc:
            last = exc
            if exc.retry_after > MAX_RETRY_AFTER:
                break
            LOG.warning("File download rate limited by Telegram (attempt %s)", attempt + 1)
            await backoff(attempt, float(exc.retry_after))
        except TRANSIENT_ERRORS as exc:
            last = exc
            LOG.warning("File download failed (%s, attempt %s)", error_category(exc), attempt + 1)
            if attempt + 1 < attempts:
                await backoff(attempt)
        finally:
            buffer.close()
    assert last is not None
    raise last


async def report_after_commit(event: CallbackQuery | Message, lang: str, text: str) -> bool:
    """Show the result of an operation that is already committed.

    Returns False if Telegram could not display it. In that case a short new message is tried
    once ("done, but the message could not be updated"); if that fails too, the result stays
    visible in the bot's menus and the audit log. Never raises for Telegram API failures.
    """
    try:
        await show(event, text)
        return True
    except (TelegramBadRequest, *TRANSIENT_ERRORS) as exc:
        LOG.warning("Operation committed, but its confirmation could not be shown (%s)", error_category(exc))
    message = event.message if isinstance(event, CallbackQuery) else event
    if isinstance(message, Message):
        try:
            await message.answer(t(lang, "done_but_message_failed"))
        except Exception as exc:  # the operation is done; only the notice failed
            LOG.warning("Fallback confirmation also failed (%s)", error_category(exc))
    return False
