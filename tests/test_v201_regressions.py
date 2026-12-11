"""Regression tests for 2.0.1: Excel import preview crash, message editing, notifier, group checks."""

from __future__ import annotations

import dataclasses
import importlib.util
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import EditMessageText, GetChat, SendMessage
from aiogram.types import ChatPermissions, InlineKeyboardMarkup, Message

from birthday_bot.bot.callbacks import Imp, Set
from birthday_bot.bot.ui import MESSAGE_LIMIT, delivery_card, edit_or_send, menu_for
from birthday_bot.i18n import t
from birthday_bot.models import DeliveryStatus as S
from birthday_bot.models import Role
from birthday_bot.services.telegram_gateway import (
    AiogramGateway,
    GroupCheck,
    NotDeliveredError,
    _classify_send_error,
)
from tests.conftest import GROUP_ID, OWNER_ID, add_employee, local, make_workbook
from tests.tg_harness import TG, telegram_html_ok

ROOT = Path(__file__).resolve().parents[1]
ADMIN = 4242


def _sample_workbook() -> bytes:
    spec = importlib.util.spec_from_file_location("make_sample", ROOT / "examples" / "make_sample.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build()


def _batches(ctx) -> list[str]:
    return [r["status"] for r in ctx.db.fetchall("SELECT status FROM import_batches ORDER BY id")]


def _employee_count(ctx) -> int:
    return int(ctx.db.scalar("SELECT COUNT(*) FROM employees"))


def _preview(tg: TG) -> tuple[SendMessage, int]:
    """The latest screen with inline buttons (the preview) and its message_id."""
    message_id, markup, text = tg.screen()
    return SendMessage(chat_id=OWNER_ID, text=text, reply_markup=markup), message_id


def _button(markup: InlineKeyboardMarkup, act: str) -> str:
    for row in markup.inline_keyboard:
        for button in row:
            if button.callback_data and Imp.unpack(button.callback_data).act == act:
                return button.callback_data
    raise AssertionError(f"no {act} button")


@pytest.fixture
def tg(ctx):
    return TG(ctx)


# --------------------------------------------------------------------------- root cause


async def test_reproduces_production_error_editing_reply_keyboard_message(tg):
    """The exact v2.0.0 pattern: send with a reply keyboard, then edit -> Telegram refuses."""
    status = await tg.bot.send_message(OWNER_ID, "⏳", reply_markup=menu_for("ru", Role.OWNER))
    with pytest.raises(TelegramBadRequest, match="message can't be edited"):
        await status.edit_text("preview", reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))


# --------------------------------------------------------------------------- import flow


async def test_import_preview_is_delivered_and_applies_only_on_confirmation(tg, ctx):
    await tg.message(OWNER_ID, t("ru", "menu_import"))
    await tg.document(OWNER_ID, _sample_workbook())
    # the analysis is a new message: the status line before it carries a reply keyboard
    assert not [m for m in tg.session.calls if isinstance(m, EditMessageText)]
    await tg.choose_default_source(OWNER_ID)
    await tg.press(OWNER_ID, "mode", "merge")
    _, _, preview_text = tg.screen()
    assert t("ru", "import_preview_title_merge") in preview_text
    assert _employee_count(ctx) == 0  # nothing written before confirmation
    assert _batches(ctx) == ["previewed"]

    await tg.press(OWNER_ID, "apply")
    assert _employee_count(ctx) == 36
    assert _batches(ctx) == ["applied"]
    assert t("ru", "import_done").split("{")[0][:10] in tg.session.texts()[-1]


async def test_import_cancel_from_preview(tg, ctx):
    await tg.message(OWNER_ID, t("ru", "menu_import"))
    await tg.import_file(OWNER_ID, _sample_workbook())
    preview_id, preview_markup, _ = tg.screen()
    apply = _button(preview_markup, "apply")
    await tg.press(OWNER_ID, "cancel")
    assert _batches(ctx) == ["cancelled"]
    assert _employee_count(ctx) == 0
    # a stale "apply" press after cancelling changes nothing
    await tg.callback(OWNER_ID, apply, message_id=preview_id)
    assert _employee_count(ctx) == 0


async def test_failed_preview_closes_batch_and_commits_nothing(tg, ctx):
    tg.session.fail_when(
        lambda m: isinstance(m, SendMessage) and isinstance(m.reply_markup, InlineKeyboardMarkup),
        TelegramNetworkError(method=SendMessage(chat_id=OWNER_ID, text="x"), message="timeout"),
    )
    await tg.document(OWNER_ID, _sample_workbook())
    assert _batches(ctx) == ["failed"]
    assert _employee_count(ctx) == 0
    assert tg.session.texts()[-1] == t("ru", "err_telegram_network")  # the admin is told, not left hanging
    actions = [r["action"] for r in ctx.audit.recent(10)]
    assert "import_failed" in actions
    with pytest.raises(Exception, match="import_expired"):
        ctx.importer.get_plan(1, OWNER_ID)


@pytest.mark.parametrize(
    "payload,file_name,error_key",
    [
        (b"this is not a zip archive", "employees.xlsx", "import_err_file_not_xlsx"),
        (b"PK\x03\x04broken", "employees.xlsx", None),
    ],
)
async def test_import_errors_are_sent_as_new_messages(tg, ctx, payload, file_name, error_key):
    await tg.document(OWNER_ID, payload, file_name)
    assert not [m for m in tg.session.calls if isinstance(m, EditMessageText)]
    last = tg.session.sent()[-1].text
    assert last != t("ru", "import_processing")
    if error_key:
        assert last == t("ru", error_key, mb=ctx.config.max_upload_mb)
    assert _batches(ctx) == []
    assert _employee_count(ctx) == 0


async def test_workbook_without_headers_creates_no_batch(tg, ctx):
    data = make_workbook({"Лист1": [["что-то", "ещё"], ["a", "b"]]})
    await tg.document(OWNER_ID, data)
    assert tg.session.sent()[-1].text == t("ru", "import_err_no_headers")
    assert _batches(ctx) == []


async def test_long_preview_is_clipped_without_breaking_html(tg, ctx, monkeypatch):
    monkeypatch.setattr("birthday_bot.bot.handlers.import_excel.PREVIEW_LINES", 500)  # force an oversized preview
    long_name = "Тест & <Компания> " + "Оченьдлиннаяфамилия " * 18
    rows = [["ФИО", "Дата рождения"]] + [[f"{long_name}{i}", "01.01"] for i in range(60)]
    await tg.import_file(OWNER_ID, make_workbook({"Январь": rows}))
    preview, _ = _preview(tg)  # the fake Telegram rejects >4096 chars or broken HTML
    assert len(preview.text) <= MESSAGE_LIMIT
    assert telegram_html_ok(preview.text)
    assert t("ru", "import_preview_truncated") in preview.text
    assert preview.text.rstrip().endswith(t("ru", "import_nothing_to_apply"))


# --------------------------------------------------------------------------- edit helper


async def test_edit_or_send_falls_back_only_for_non_editable_messages(tg):
    sent = await tg.bot.send_message(OWNER_ID, "status", reply_markup=menu_for("ru", Role.OWNER))
    result = await edit_or_send(sent, "<b>new</b>")
    assert isinstance(result, Message) and result.message_id != sent.message_id
    assert tg.session.sent()[-1].text == "<b>new</b>"

    inline = await tg.bot.send_message(OWNER_ID, "card")
    edited = await edit_or_send(inline, "card v2")
    assert edited is not None and edited.message_id == inline.message_id
    assert await edit_or_send(edited, "card v2") is None  # "message is not modified" is not an error

    with pytest.raises(TelegramBadRequest, match="can't parse entities"):
        await edit_or_send(edited, "<b>broken")  # real bugs are never hidden


def test_delivery_card_with_long_greeting_keeps_valid_html(ctx):
    emp = add_employee(ctx, "Длинный Текст", 10, 12)
    d = ctx.deliveries.ensure(emp, "2026-12-10")
    body = "<b>С днём рождения!</b> " + "Желаем счастья & здоровья. " * 160
    card = delivery_card(ctx, dataclasses.replace(d, message_text=body), ctx.employees.get(emp), "ru")
    assert len(card) <= MESSAGE_LIMIT
    assert telegram_html_ok(card)
    assert card.endswith("…")


# --------------------------------------------------------------------------- notifier


async def test_unreachable_admin_is_muted_reported_once_and_unmuted(tg, ctx, gateway):
    ctx.admins.add(ADMIN, OWNER_ID)
    gateway.dm_errors[ADMIN] = NotDeliveredError("chat_not_found", retryable=False)

    assert await ctx.notifier.notify("k1", "notify_backup_failed", min_interval=0) == 1  # owner got it
    owner_msgs = [text for uid, text in gateway.direct_messages if uid == OWNER_ID]
    assert any(str(ADMIN) in text for text in owner_msgs)  # owner told who is unreachable
    assert ctx.notifier.unreachable() == {ADMIN: "chat_not_found"}

    before = len(gateway.direct_messages)
    await ctx.notifier.notify("k2", "notify_backup_failed", min_interval=0)
    await ctx.notifier.notify("k3", "notify_backup_failed", min_interval=0)
    owner_reports = [text for uid, text in gateway.direct_messages[before:] if str(ADMIN) in text]
    assert owner_reports == []  # no repeated "unreachable" reports, no retries to the admin

    from birthday_bot.bot.handlers.status import status_text

    assert str(ADMIN) in status_text(ctx, "ru")

    del gateway.dm_errors[ADMIN]
    await tg.message(ADMIN, "/start")  # the admin opened the bot
    assert ctx.notifier.unreachable() == {}
    await ctx.notifier.notify("k4", "notify_backup_failed", min_interval=0)
    assert gateway.direct_messages[-1][0] in (ADMIN, OWNER_ID)
    assert any(uid == ADMIN for uid, _ in gateway.direct_messages)


async def test_group_message_from_admin_does_not_unmute(tg, ctx, gateway):
    ctx.admins.add(ADMIN, OWNER_ID)
    gateway.dm_errors[ADMIN] = NotDeliveredError("forbidden", retryable=False)
    await ctx.notifier.notify("k", "notify_backup_failed", min_interval=0)
    await tg.message(ADMIN, "hello", chat_id=GROUP_ID, chat_type="supergroup")
    assert ctx.notifier.unreachable() == {ADMIN: "forbidden"}


async def test_transient_failure_does_not_consume_rate_limit(ctx, gateway):
    from birthday_bot.services.telegram_gateway import AmbiguousDeliveryError

    gateway.dm_errors[OWNER_ID] = AmbiguousDeliveryError("network")
    assert await ctx.notifier.notify("rl", "notify_backup_failed", owners_only=True, min_interval=3600) == 0
    del gateway.dm_errors[OWNER_ID]
    assert await ctx.notifier.notify("rl", "notify_backup_failed", owners_only=True, min_interval=3600) == 1
    assert await ctx.notifier.notify("rl", "notify_backup_failed", owners_only=True, min_interval=3600) == 0


# --------------------------------------------------------------------------- group delivery


def _enable(ctx):
    ctx.settings.set("auto_enabled", "1")


def _status(ctx, emp):
    return ctx.deliveries.for_employee_year(emp, 2026).status


async def test_group_send_refusal_defers_with_one_alert_and_retries_after_fix(ctx, gateway, clock):
    a = add_employee(ctx, "Первый Именинник", 10, 12)
    b = add_employee(ctx, "Второй Именинник", 10, 12)
    gateway.send_errors += [NotDeliveredError("chat_not_found", retryable=False)] * 2
    _enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert _status(ctx, a) == S.DEFERRED and _status(ctx, b) == S.DEFERRED
    alerts = [text for _, text in gateway.direct_messages if "chat_not_found" in text]
    assert len(alerts) == 1  # one alert for the group problem, not one per person
    assert gateway.group_messages == []

    clock.set(local(2026, 12, 10, 9, 45))  # admin fixed the group; backoff elapsed
    await ctx.delivery.tick()
    assert _status(ctx, a) == S.SENT and _status(ctx, b) == S.SENT
    assert len(gateway.group_messages) == 2


async def test_group_refusal_until_window_closes_is_skipped_not_sent(ctx, gateway, clock):
    a = add_employee(ctx, "Поздний Именинник", 10, 12)
    gateway.send_errors += [NotDeliveredError("no_rights", retryable=False)] * 50
    _enable(ctx)
    for hour, minute in [(9, 0), (9, 40), (10, 20), (11, 0), (16, 59), (17, 30)]:
        clock.set(local(2026, 12, 10, hour, minute))
        await ctx.delivery.tick()
    assert _status(ctx, a) == S.SKIPPED
    assert gateway.group_messages == []


async def test_other_permanent_send_errors_still_fail(ctx, gateway, clock):
    a = add_employee(ctx, "Плохой Запрос", 10, 12)
    gateway.send_errors.append(NotDeliveredError("bad_request", retryable=False))
    _enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert _status(ctx, a) == S.FAILED


async def test_group_not_configured_alerts_once_per_day(ctx, gateway, clock):
    ctx.settings.set("group_chat_id", "")
    for i in range(3):
        add_employee(ctx, f"Именинник Номер{'абв'[i]}", 10, 12)
    _enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    missing = t("ru", "notify_group_missing")
    assert sum(1 for _, text in gateway.direct_messages if text == missing) == 1


def test_not_enough_rights_is_classified():
    exc = TelegramBadRequest(
        method=SendMessage(chat_id=1, text="x"),
        message="Bad Request: not enough rights to send text messages to the chat",
    )
    result = _classify_send_error(exc)
    assert isinstance(result, NotDeliveredError) and result.reason == "no_rights" and not result.retryable


# --------------------------------------------------------------------------- group configuration checks


class _GroupBot:
    id = 123456789

    def __init__(self, member=None, chat_exc=None, permissions=None):
        self.member, self.chat_exc, self.permissions = member, chat_exc, permissions

    async def get_chat(self, chat_id):
        if self.chat_exc:
            raise self.chat_exc
        from types import SimpleNamespace

        return SimpleNamespace(title="Corporate", permissions=self.permissions)

    async def get_chat_member(self, chat_id, user_id):
        return self.member


def _member(status, **extra):
    from types import SimpleNamespace

    return SimpleNamespace(status=status, **extra)


GET = GetChat(chat_id=GROUP_ID)


@pytest.mark.parametrize(
    "bot,expected",
    [
        (_GroupBot(_member("administrator")), GroupCheck(True, True, "", "Corporate")),
        # v2.1.0: posting rights are enough, administrator status is no longer required
        (_GroupBot(_member("member")), GroupCheck(True, False, "", "Corporate")),
        (
            _GroupBot(_member("member"), permissions=ChatPermissions(can_send_messages=False)),
            GroupCheck(False, False, "bot_cannot_post", "Corporate"),
        ),
        (
            _GroupBot(_member("restricted", is_member=True, can_send_messages=False)),
            GroupCheck(False, False, "bot_cannot_post", "Corporate"),
        ),
        (_GroupBot(_member("left")), GroupCheck(False, False, "bot_not_member", "Corporate")),
        (
            _GroupBot(chat_exc=TelegramBadRequest(method=GET, message="Bad Request: chat not found")),
            GroupCheck(False, False, "chat_not_found"),
        ),
        (
            _GroupBot(chat_exc=TelegramNetworkError(method=GET, message="timeout")),
            GroupCheck(False, False, "api_unavailable"),
        ),
    ],
)
async def test_check_group_classification(bot, expected):
    assert await AiogramGateway(bot).check_group(GROUP_ID) == expected  # type: ignore[arg-type]


async def test_setgroup_reports_missing_posting_rights_to_owner(tg, ctx, gateway):
    gateway.group_check = GroupCheck(False, False, "bot_cannot_post", "Corporate")
    ctx.settings.set("group_chat_id", "")  # first-time binding (replacing a group needs a confirmation)
    await tg.message(OWNER_ID, "/setgroup", chat_id=GROUP_ID - 1, chat_type="supergroup")
    assert ctx.settings.group_chat_id == GROUP_ID - 1
    owner_texts = [text for uid, text in gateway.direct_messages if uid == OWNER_ID]
    assert any(t("ru", "group_problem_bot_cannot_post") in text for text in owner_texts)


async def test_settings_group_check_shows_precise_problem_and_is_owner_only(tg, ctx, gateway):
    gateway.group_check = GroupCheck(False, False, "bot_cannot_post", "Corporate")
    await tg.callback(OWNER_ID, Set(act="group_check").pack())
    assert t("ru", "group_problem_bot_cannot_post") in tg.session.texts()[-1]

    ctx.admins.add(ADMIN, OWNER_ID)
    before = len(tg.session.texts())
    await tg.callback(ADMIN, Set(act="group_check").pack())
    assert tg.session.alerts()[-1] == t("ru", "access_denied")
    assert len(tg.session.texts()) == before


async def test_settings_group_check_follows_supergroup_migration(tg, ctx, gateway):
    checks = [GroupCheck(False, False, "chat_migrated", new_chat_id=-100999), GroupCheck(True, True, "", "Corporate")]

    async def check_group(chat_id):
        return checks.pop(0)

    gateway.check_group = check_group
    await tg.callback(OWNER_ID, Set(act="group_check").pack())
    assert ctx.settings.group_chat_id == -100999
    assert t("ru", "group_check_ok") in tg.session.texts()[-1]
