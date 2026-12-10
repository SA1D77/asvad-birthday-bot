"""End-to-end handler tests: real aiogram Dispatcher, Bot API replaced by an in-memory session."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetChatMember, SendMessage, TelegramMethod
from aiogram.types import CallbackQuery, Chat, ChatMemberMember, Message, Update, User

from birthday_bot.bot.app import build_dispatcher
from birthday_bot.bot.callbacks import Cfm, Emp, Nav, Set, now_minutes
from birthday_bot.i18n import t
from tests.conftest import FAKE_TOKEN, GROUP_ID, OWNER_ID, add_employee

BOT_ID = 123456789
STRANGER = 777
_ids = itertools.count(1)


class RecordingSession(BaseSession):
    """Answers every Bot API call locally and records it."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:  # noqa: ASYNC109 (aiogram signature)
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            return Message(
                message_id=next(_ids),
                date=datetime.now(UTC),
                chat=Chat(id=int(method.chat_id or 0), type="private"),
                text=method.text,
            )
        if isinstance(method, GetChatMember):
            return ChatMemberMember(user=User(id=BOT_ID, is_bot=True, first_name="bot"))
        return True

    async def close(self) -> None:
        return None

    async def stream_content(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def texts(self) -> list[str]:
        return [m.text for m in self.calls if isinstance(m, (SendMessage, EditMessageText))]

    def alerts(self) -> list[str]:
        return [m.text or "" for m in self.calls if isinstance(m, AnswerCallbackQuery)]


@pytest.fixture
def tg(ctx):
    session = RecordingSession()
    bot = Bot(FAKE_TOKEN, session=session)
    dp = build_dispatcher(ctx)

    async def message(user_id: int, text: str, chat_id: int | None = None, chat_type: str = "private") -> None:
        chat = Chat(id=chat_id or user_id, type=chat_type, title="Group" if chat_type != "private" else None)
        msg = Message(
            message_id=next(_ids),
            date=datetime.now(UTC),
            chat=chat,
            from_user=User(id=user_id, is_bot=False, first_name="U"),
            text=text,
        )
        await dp.feed_update(bot, Update(update_id=next(_ids), message=msg))

    async def callback(user_id: int, data: str) -> None:
        msg = Message(
            message_id=next(_ids),
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type="private"),
            from_user=User(id=BOT_ID, is_bot=True, first_name="bot"),
            text="old",
        )
        query = CallbackQuery(
            id=str(next(_ids)),
            from_user=User(id=user_id, is_bot=False, first_name="U"),
            chat_instance="ci",
            message=msg,
            data=data,
        )
        await dp.feed_update(bot, Update(update_id=next(_ids), callback_query=query))

    class TG:
        pass

    obj = TG()
    obj.session, obj.message, obj.callback = session, message, callback  # type: ignore[attr-defined]
    obj.bot = bot  # type: ignore[attr-defined]
    return obj


async def test_owner_start_shows_admin_menu(tg, ctx):
    await tg.message(OWNER_ID, "/start")
    assert tg.session.texts()[-1] == t("ru", "welcome_admin", company="ASVAD Logistics")
    markup = tg.session.calls[-1].reply_markup
    labels = [b.text for row in markup.keyboard for b in row]
    assert t("ru", "menu_backups") in labels  # owner-only section


async def test_stranger_gets_employee_menu_only(tg, ctx):
    await tg.message(STRANGER, "/start")
    markup = tg.session.calls[-1].reply_markup
    labels = [b.text for row in markup.keyboard for b in row]
    assert t("ru", "menu_employees") not in labels
    assert t("ru", "menu_import") not in labels


@pytest.mark.parametrize("label_key", ["menu_employees", "menu_import", "menu_settings", "menu_backups", "menu_today"])
async def test_stranger_cannot_open_admin_sections(tg, ctx, label_key):
    add_employee(ctx, "Секретный Сотрудник", 1, 2)
    await tg.message(STRANGER, t("ru", label_key))
    joined = "\n".join(tg.session.texts())
    assert "Секретный" not in joined
    assert tg.session.texts()[-1] == t("ru", "unknown_employee")


async def test_forged_admin_callback_is_denied_and_changes_nothing(tg, ctx):
    emp = add_employee(ctx, "Защищённый Сотрудник", 1, 2)
    await tg.callback(STRANGER, Cfm(act="deact", id=emp, ts=now_minutes()).pack())
    assert ctx.employees.get(emp).is_active
    assert tg.session.alerts()[-1] == t("ru", "access_denied")
    await tg.callback(STRANGER, Set(act="toggle", val="auto_enabled").pack())
    assert not ctx.settings.get_bool("auto_enabled")


async def test_admin_cannot_use_owner_only_backups(tg, ctx):
    ctx.admins.add(4242, OWNER_ID)
    await tg.callback(4242, Nav(to="backups").pack())
    assert tg.session.alerts()[-1] == t("ru", "err_expired")


async def test_expired_confirmation_is_rejected(tg, ctx):
    emp = add_employee(ctx, "Старое Подтверждение", 1, 2)
    await tg.callback(OWNER_ID, Cfm(act="deact", id=emp, ts=now_minutes() - 120).pack())
    assert ctx.employees.get(emp).is_active
    assert tg.session.alerts()[-1] == t("ru", "err_expired")


async def test_fresh_confirmation_works_for_admin(tg, ctx):
    emp = add_employee(ctx, "Новое Подтверждение", 1, 2)
    await tg.callback(OWNER_ID, Cfm(act="deact", id=emp, ts=now_minutes()).pack())
    assert not ctx.employees.get(emp).is_active
    assert ctx.audit.recent(5)[0]["action"] == "employee_deactivate"


async def test_registration_deep_link_links_account(tg, ctx):
    emp = add_employee(ctx, "Новый Сотрудник", 1, 2)
    code, _ = ctx.linking.create_code(emp, OWNER_ID)
    await tg.message(555, f"/start reg_{code.replace('-', '')}")
    link = ctx.links.by_user(555)
    assert link is not None and link["employee_id"] == emp
    # code is single-use
    await tg.message(556, f"/start reg_{code.replace('-', '')}")
    assert ctx.links.by_user(556) is None


async def test_setgroup_ignored_for_non_owner_and_works_for_owner(tg, ctx):
    ctx.settings.set("group_chat_id", "")
    await tg.message(STRANGER, "/setgroup", chat_id=GROUP_ID, chat_type="supergroup")
    assert ctx.settings.group_chat_id is None
    assert tg.session.texts() == []  # nothing revealed in the group
    await tg.message(OWNER_ID, "/setgroup", chat_id=GROUP_ID, chat_type="supergroup")
    assert ctx.settings.group_chat_id == GROUP_ID


async def test_group_messages_from_strangers_get_no_reply(tg, ctx):
    await tg.message(STRANGER, "привет", chat_id=GROUP_ID, chat_type="supergroup")
    await tg.message(STRANGER, "/start", chat_id=GROUP_ID, chat_type="supergroup")
    assert tg.session.texts() == []


async def test_rate_limit_stops_flooding(tg, ctx):
    for _ in range(40):
        await tg.message(STRANGER, "/help")
    texts = tg.session.texts()
    assert texts.count(t("ru", "rate_limited")) == 1
    assert len(texts) <= 26


async def test_employee_card_shows_no_birth_year(tg, ctx):
    emp = add_employee(ctx, "Карточка Сотрудника", 15, 3)
    await tg.callback(OWNER_ID, Emp(act="view", id=emp).pack())
    card = tg.session.texts()[-1]
    assert "15" in card and "Карточка" in card
    assert ctx.db.scalar("SELECT COUNT(*) FROM pragma_table_info('employees') WHERE name LIKE '%year%'") == 0


async def test_dispatcher_can_be_built_twice(ctx):
    build_dispatcher(ctx)
    build_dispatcher(ctx)
