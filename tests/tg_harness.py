"""In-memory Telegram Bot API for driving the real aiogram Dispatcher in tests.

The fake enforces the Bot API rules that matter for this project, so a handler that breaks
them fails in tests exactly as it would in production:

* a message sent with a reply keyboard (ReplyKeyboardMarkup / ReplyKeyboardRemove / ForceReply)
  can never be edited -> ``Bad Request: message can't be edited``;
* text longer than 4096 characters -> ``Bad Request: message is too long``;
* malformed or unbalanced HTML -> ``Bad Request: can't parse entities``;
* editing to identical content -> ``Bad Request: message is not modified``.
"""

from __future__ import annotations

import itertools
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    GetChatMember,
    GetFile,
    SendDocument,
    SendMessage,
    TelegramMethod,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberMember,
    Document,
    File,
    ForceReply,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)

from birthday_bot.bot.app import build_dispatcher
from tests.conftest import FAKE_TOKEN

BOT_ID = 123456789
TELEGRAM_TEXT_LIMIT = 4096
_ids = itertools.count(1000)
_ALLOWED_TAGS = {
    "b",
    "strong",
    "i",
    "em",
    "u",
    "ins",
    "s",
    "strike",
    "del",
    "code",
    "pre",
    "a",
    "blockquote",
    "tg-spoiler",
}


class _HtmlChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.ok = True

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag not in _ALLOWED_TAGS:
            self.ok = False
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack.pop() != tag:
            self.ok = False


def telegram_html_ok(text: str) -> bool:
    """Approximation of Telegram's HTML parse-mode validation."""
    if "<" in text.replace("&lt;", ""):
        checker = _HtmlChecker()
        checker.feed(text)
        checker.close()
        if not checker.ok or checker.stack:
            return False
    # a bare '&' that does not start an entity, or a half-cut entity, is rejected
    import re

    return all(re.match(r"&(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);", text[i:]) for i in range(len(text)) if text[i] == "&")


def _plain_len(text: str) -> int:
    import html
    import re

    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


class FakeTelegram(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self.messages: dict[int, dict[str, Any]] = {}  # message_id -> {"reply_kb": bool, "text": str}
        self.files: dict[str, bytes] = {}
        self.failures: list[tuple[Callable[[TelegramMethod[Any]], bool], Exception]] = []
        self.screens: list[tuple[int, InlineKeyboardMarkup, str]] = []  # (message_id, markup, text) shown

    def fail_when(self, predicate: Callable[[TelegramMethod[Any]], bool], exc: Exception) -> None:
        self.failures.append((predicate, exc))

    def register_inline_message(self, message_id: int, text: str) -> None:
        self.messages[message_id] = {"reply_kb": False, "text": text}

    def _bad(self, method: TelegramMethod[Any], text: str) -> TelegramBadRequest:
        return TelegramBadRequest(method=method, message=f"Bad Request: {text}")

    def _check_text(self, method: TelegramMethod[Any], text: str) -> None:
        if _plain_len(text) > TELEGRAM_TEXT_LIMIT:
            raise self._bad(method, "message is too long")
        if not telegram_html_ok(text):
            raise self._bad(method, "can't parse entities: unexpected end tag")

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:  # noqa: ASYNC109 (aiogram signature)
        self.calls.append(method)
        for i, (predicate, exc) in enumerate(self.failures):
            if predicate(method):
                del self.failures[i]
                raise exc
        if isinstance(method, SendMessage):
            self._check_text(method, method.text)
            message_id = next(_ids)
            reply_kb = isinstance(method.reply_markup, (ReplyKeyboardMarkup, ReplyKeyboardRemove, ForceReply))
            self.messages[message_id] = {"reply_kb": reply_kb, "text": method.text}
            if isinstance(method.reply_markup, InlineKeyboardMarkup):
                self.screens.append((message_id, method.reply_markup, method.text))
            return self._message(message_id, int(method.chat_id), method.text).as_(bot)
        if isinstance(method, EditMessageText):
            stored = self.messages.get(int(method.message_id or 0))
            if stored is None:
                raise self._bad(method, "message to edit not found")
            if stored["reply_kb"]:
                raise self._bad(method, "message can't be edited")
            self._check_text(method, method.text)
            if stored["text"] == method.text and method.reply_markup is None:
                raise self._bad(method, "message is not modified")
            stored["text"] = method.text
            if isinstance(method.reply_markup, InlineKeyboardMarkup):
                self.screens.append((int(method.message_id or 0), method.reply_markup, method.text))
            return self._message(int(method.message_id or 0), int(method.chat_id or 0), method.text).as_(bot)
        if isinstance(method, SendDocument):
            return self._message(next(_ids), int(method.chat_id), None)
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id=method.file_id, file_path=f"documents/{method.file_id}")
        if isinstance(method, GetChatMember):
            return ChatMemberMember(user=User(id=BOT_ID, is_bot=True, first_name="bot"))
        return True

    @staticmethod
    def _message(message_id: int, chat_id: int, text: str | None) -> Message:
        return Message(message_id=message_id, date=datetime.now(UTC), chat=Chat(id=chat_id, type="private"), text=text)

    async def stream_content(  # type: ignore[override]
        self,
        url: str,
        headers: Any = None,
        timeout: int = 30,  # noqa: ASYNC109 (aiogram signature)
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        file_id = url.rsplit("/", 1)[-1]
        yield self.files[file_id]

    async def close(self) -> None:
        return None

    # ---- inspection helpers ------------------------------------------------------
    def sent(self) -> list[SendMessage]:
        return [m for m in self.calls if isinstance(m, SendMessage)]

    def texts(self) -> list[str]:
        return [m.text for m in self.calls if isinstance(m, (SendMessage, EditMessageText))]

    def alerts(self) -> list[str]:
        return [m.text or "" for m in self.calls if isinstance(m, AnswerCallbackQuery)]


class TG:
    """Feeds updates into a freshly built dispatcher."""

    def __init__(self, ctx: Any) -> None:
        self.session = FakeTelegram()
        self.bot = Bot(FAKE_TOKEN, session=self.session)
        self.dp = build_dispatcher(ctx)

    async def message(self, user_id: int, text: str, chat_id: int | None = None, chat_type: str = "private") -> None:
        chat = Chat(id=chat_id or user_id, type=chat_type, title="Group" if chat_type != "private" else None)
        msg = Message(
            message_id=next(_ids),
            date=datetime.now(UTC),
            chat=chat,
            from_user=User(id=user_id, is_bot=False, first_name="U"),
            text=text,
        )
        await self.dp.feed_update(self.bot, Update(update_id=next(_ids), message=msg))

    async def document(self, user_id: int, data: bytes, file_name: str = "employees.xlsx") -> None:
        file_id = f"f{next(_ids)}"
        self.session.files[file_id] = data
        msg = Message(
            message_id=next(_ids),
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="U"),
            document=Document(file_id=file_id, file_unique_id=file_id, file_name=file_name, file_size=len(data)),
        )
        await self.dp.feed_update(self.bot, Update(update_id=next(_ids), message=msg))

    def screen(self) -> tuple[int, InlineKeyboardMarkup, str]:
        """The latest message shown with inline buttons: (message_id, markup, text)."""
        assert self.session.screens, "no inline keyboard was shown"
        return self.session.screens[-1]

    def button(self, act: str, arg: str | None = None, prefix: str = "i") -> str:
        """callback_data of the button with this action on the latest screen."""
        from birthday_bot.bot.callbacks import Imp

        _, markup, _ = self.screen()
        for row in markup.inline_keyboard:
            for b in row:
                data = b.callback_data or ""
                if not data.startswith(prefix + ":"):
                    continue
                if prefix == "i":
                    cb = Imp.unpack(data)
                    if cb.act == act and (arg is None or cb.arg == arg):
                        return data
                elif data.split(":")[1] == act:
                    return data
        raise AssertionError(f"no {act!r} button on the latest screen")

    def has_button(self, act: str, arg: str | None = None) -> bool:
        try:
            self.button(act, arg)
        except AssertionError:
            return False
        return True

    async def press(self, user_id: int, act: str, arg: str | None = None) -> None:
        message_id, _, _ = self.screen()
        await self.callback(user_id, self.button(act, arg), message_id=message_id)

    async def import_file(
        self, user_id: int, data: bytes, source: str | None = None, mode: str = "merge", sheet: str | None = None
    ) -> None:
        """Upload a workbook and walk the dialog to the preview (source: monthly/general/all/sheet)."""
        await self.document(user_id, data)
        if sheet is not None:
            await self.press(user_id, "sheet", sheet)
        elif source is not None:
            await self.press(user_id, "src", source)
        else:
            await self.choose_default_source(user_id)
        await self.press(user_id, "mode", mode)

    async def choose_default_source(self, user_id: int) -> None:
        """Pick the broadest offered source: all sheets, else monthly, else general, else the only sheet."""
        for act, arg in (("src", "all"), ("src", "monthly"), ("src", "general"), ("sheet", None)):
            if self.has_button(act, arg):
                await self.press(user_id, act, arg)
                return
        raise AssertionError("no source button on the analysis screen")

    async def callback(self, user_id: int, data: str, message_id: int | None = None) -> None:
        """Press an inline button. ``message_id`` targets a real earlier message (default: a fresh one)."""
        if message_id is None:
            message_id = next(_ids)
            self.session.register_inline_message(message_id, "old")
        text = self.session.messages.get(message_id, {}).get("text", "old")
        msg = Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=BOT_ID, is_bot=True, first_name="bot"),
            text=text,
        )
        query = CallbackQuery(
            id=str(next(_ids)),
            from_user=User(id=user_id, is_bot=False, first_name="U"),
            chat_instance="ci",
            message=msg,
            data=data,
        )
        await self.dp.feed_update(self.bot, Update(update_id=next(_ids), callback_query=query))
