"""End-to-end handler tests: real aiogram Dispatcher, Bot API replaced by an in-memory session."""

from __future__ import annotations

import pytest

from birthday_bot.bot.app import build_dispatcher
from birthday_bot.bot.callbacks import Cfm, Emp, Nav, Set, now_minutes
from birthday_bot.i18n import t
from tests.conftest import GROUP_ID, OWNER_ID, add_employee
from tests.tg_harness import TG

STRANGER = 777


@pytest.fixture
def tg(ctx):
    return TG(ctx)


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
