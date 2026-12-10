"""Regression tests for 2.1.0: no employee Telegram linking, import modes, employee database reset,
and the upgrade path from 2.0.1."""

from __future__ import annotations

import re
import sqlite3

import pytest
from aiogram.methods import GetChatMember, SendMessage
from aiogram.types import InlineKeyboardMarkup

from birthday_bot.bot.callbacks import Dbm, Imp, Nav, Set
from birthday_bot.context import build_context
from birthday_bot.db import Database
from birthday_bot.i18n import t
from birthday_bot.migrations import MIGRATIONS, current_version, has_user_data, migrate
from birthday_bot.models import DeliveryStatus as S
from birthday_bot.services.backup import BackupService, verify_backup_file
from birthday_bot.services.employee_reset import ResetError
from birthday_bot.services.gemini import GeminiClient
from birthday_bot.services.telegram_gateway import AiogramGateway
from tests.conftest import GROUP_ID, OWNER_ID, add_employee, local, make_workbook
from tests.tg_harness import TG

ADMIN = 4242
STRANGER = 777
HDR = ["ФИО", "Дата рождения"]


@pytest.fixture
def tg(ctx):
    return TG(ctx)


def _enable(ctx) -> None:
    ctx.settings.set("auto_enabled", "1")


def _count(ctx, table: str) -> int:
    return int(ctx.db.scalar(f"SELECT COUNT(*) FROM {table}"))  # noqa: S608 - fixed table names in tests


def _markup(tg: TG) -> InlineKeyboardMarkup:
    for call in reversed(tg.session.calls):
        markup = getattr(call, "reply_markup", None)
        if isinstance(markup, InlineKeyboardMarkup):
            return markup
    raise AssertionError("no inline keyboard was shown")


def _dbm_button(tg: TG, act: str) -> str:
    for row in _markup(tg).inline_keyboard:
        for button in row:
            data = button.callback_data or ""
            if data.startswith("m:") and Dbm.unpack(data).act == act:
                return data
    raise AssertionError(f"no {act} button")


async def _congratulate_today(ctx, clock) -> None:
    _enable(ctx)
    clock.set(local(2026, 12, 10, 9, 5))
    await ctx.delivery.tick()


# --------------------------------------------------------------------------- delivery without Telegram IDs


async def test_employee_without_telegram_account_is_congratulated(ctx, gateway, clock):
    emp = add_employee(ctx, "Каримова Нилуфар", 10, 12)  # no Telegram account anywhere
    await _congratulate_today(ctx, clock)
    assert len(gateway.group_messages) == 1
    chat_id, text = gateway.group_messages[0]
    assert chat_id == GROUP_ID
    assert "Нилуфар" in text
    assert ctx.deliveries.for_employee_year(emp, 2026).status == S.SENT


async def test_no_membership_check_and_no_mentions_through_real_gateway(ctx, clock):
    """Drive the real aiogram gateway against the strict fake Telegram API."""
    harness = TG(ctx)
    real = AiogramGateway(harness.bot)
    ctx.delivery.gateway = real
    ctx.gateway = real
    add_employee(ctx, "Ли Анна-Мария", 10, 12)
    add_employee(ctx, "Абдуллаев Шерзод", 10, 12)
    await _congratulate_today(ctx, clock)
    calls = harness.session.calls
    assert not [c for c in calls if isinstance(c, GetChatMember)]  # no employee membership lookups
    group_posts = [c for c in calls if isinstance(c, SendMessage) and int(c.chat_id) == GROUP_ID]
    assert len(group_posts) == 2
    for post in group_posts:
        assert "tg://" not in post.text and "<a " not in post.text
        assert not re.search(r"@\w", post.text)  # no @username mentions
        assert not post.entities  # no text_mention entities


async def test_gemini_text_with_mentions_or_links_is_rejected(ctx, gateway, clock, fake_generate):
    fake_generate.outputs = [
        "Поздравляем @someone! Желаем здоровья, успехов, вдохновения и радости в каждом новом дне года!",
        "Подробности по ссылке tg://user?id=123 — желаем здоровья, счастья и больших побед в новом году!",
    ] * 3
    add_employee(ctx, "Примеров Даврон", 10, 12)
    await _congratulate_today(ctx, clock)
    (_, text), *_ = gateway.group_messages
    assert "@someone" not in text and "tg://" not in text


async def test_gemini_failure_does_not_prevent_congratulation(ctx, gateway, clock, fake_generate):
    fake_generate.outputs = [RuntimeError("Gemini is down")] * 10
    emp = add_employee(ctx, "Примеров Даврон", 10, 12)
    await _congratulate_today(ctx, clock)
    assert len(gateway.group_messages) == 1
    d = ctx.deliveries.for_employee_year(emp, 2026)
    assert d.status == S.SENT and d.text_source == "fallback"


async def test_duplicate_prevention_still_works(ctx, gateway, clock):
    add_employee(ctx, "Примеров Даврон", 10, 12)
    await _congratulate_today(ctx, clock)
    clock.set(local(2026, 12, 10, 9, 30))
    await ctx.delivery.tick()
    clock.set(local(2026, 12, 10, 12, 0))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1


def test_employee_model_and_schema_have_no_telegram_fields(ctx):
    from birthday_bot.models import Employee

    assert not {"telegram_user_id", "membership_status", "linked"} & set(Employee.__dataclass_fields__)
    tables = {r[0] for r in ctx.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not {"telegram_links", "registration_codes"} & tables
    assert not hasattr(ctx, "links") and not hasattr(ctx, "linking")


# --------------------------------------------------------------------------- interface clean-up


async def test_admin_menu_matches_v210_layout(tg, ctx):
    await tg.message(OWNER_ID, "/start")
    markup = tg.session.calls[-1].reply_markup
    labels = [b.text for row in markup.keyboard for b in row]
    expected = [
        "menu_today",
        "menu_upcoming",
        "menu_employees",
        "menu_import",
        "menu_export",
        "menu_preview",
        "menu_history",
        "menu_settings",
        "menu_status",
        "menu_backups",
        "menu_help",
    ]
    assert labels == [t("ru", k) for k in expected]


async def test_old_registration_link_does_nothing(tg, ctx):
    emp = add_employee(ctx, "Новый Сотрудник", 1, 2)
    await tg.message(STRANGER, "/start reg_ABCDEFGH23")
    assert tg.session.texts()[-1].startswith(t("ru", "welcome_guest", company="X", user_id=0)[:20])
    assert ctx.role(STRANGER).value == "none"
    assert ctx.employees.get(emp) is not None


@pytest.mark.parametrize("command", ["/register", "/status"])
async def test_removed_employee_commands_reveal_nothing(tg, ctx, command):
    add_employee(ctx, "Секретный Сотрудник", 1, 2)
    await tg.message(STRANGER, command)
    joined = "\n".join(tg.session.texts())
    assert "Секретный" not in joined


def test_no_linking_texts_remain():
    from birthday_bot.i18n import RU, UZ

    for table in (RU, UZ):
        for key in table:
            assert not key.startswith(("reg_", "link_", "membership_")), key
            assert key not in {"menu_linking", "emp_register", "emp_status", "legend_links", "card_linked"}


# --------------------------------------------------------------------------- import modes


async def _plan(ctx, rows, mode):
    result = await ctx.importer.parse(make_workbook({"S": [HDR, *rows]}), ctx.delivery.now_local().date())
    return ctx.importer.build_plan(result, OWNER_ID, "test.xlsx", mode)


async def test_replace_keeps_history_so_a_returning_employee_is_not_congratulated_twice(ctx, gateway, clock):
    stays = add_employee(ctx, "Остаётся Сотрудник", 10, 12)
    leaves = add_employee(ctx, "Уходит Сотрудник", 10, 12)
    await _congratulate_today(ctx, clock)
    assert len(gateway.group_messages) == 2
    plan = await _plan(ctx, [["Остаётся Сотрудник", "10.12.1990"]], "replace")
    assert [e.id for e in plan.deactivate] == [leaves]
    outcome = await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert outcome.deactivated == 1 and outcome.backup_file
    assert ctx.deliveries.for_employee_year(leaves, 2026).status == S.SENT  # history kept
    # HR re-adds the person the same day: the same record is reactivated, not re-created ...
    plan = await _plan(ctx, [["Остаётся Сотрудник", "10.12.1990"], ["Уходит Сотрудник", "10.12.1990"]], "merge")
    assert [e.id for e, _ in plan.reactivate] == [leaves]
    await ctx.importer.apply(plan.batch_id, OWNER_ID)
    # ... so duplicate prevention still knows they were congratulated this year.
    clock.set(local(2026, 12, 10, 10, 0))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 2
    assert ctx.employees.get(stays).is_active


async def test_replace_is_refused_when_the_file_has_errors(ctx):
    add_employee(ctx, "Есть Сотрудник", 1, 1)
    add_employee(ctx, "Другой Сотрудник", 2, 2)
    plan = await _plan(ctx, [["Есть Сотрудник", "01.01.1990"], ["Сломанная Строка", "35.13.1990"]], "replace")
    assert plan.replace_blocker == "replace_has_errors"
    from birthday_bot.services.importer import ImportError_

    with pytest.raises(ImportError_) as exc:
        await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert exc.value.code == "replace_has_errors"
    assert ctx.employees.counts() == {"active": 2, "inactive": 0}


async def test_replace_requires_second_confirmation_in_the_bot(tg, ctx):
    add_employee(ctx, "Остаётся Сотрудник", 1, 1)
    add_employee(ctx, "Уходит Сотрудник", 2, 2)
    await tg.message(OWNER_ID, t("ru", "menu_import"))
    await tg.callback(OWNER_ID, Nav(to="imp_mode", arg="replace").pack())
    await tg.document(OWNER_ID, make_workbook({"S": [HDR, ["Остаётся Сотрудник", "01.01.1990"]]}))
    preview = [m for m in tg.session.sent() if isinstance(m.reply_markup, InlineKeyboardMarkup)][-1]
    assert t("ru", "import_preview_title_replace") in preview.text
    acts = {Imp.unpack(b.callback_data).act for row in preview.reply_markup.inline_keyboard for b in row}
    assert "apply" not in acts and "ask_replace" in acts  # no one-click replacement
    batch = Imp.unpack(preview.reply_markup.inline_keyboard[0][0].callback_data).id
    # a forged one-step "apply" on a replace plan changes nothing
    from birthday_bot.bot.callbacks import now_minutes

    await tg.callback(OWNER_ID, Imp(act="apply", id=batch, ts=now_minutes()).pack())
    assert ctx.employees.counts() == {"active": 2, "inactive": 0}
    # first confirmation only shows the dialog
    await tg.callback(OWNER_ID, Imp(act="ask_replace", id=batch, ts=now_minutes()).pack())
    assert ctx.employees.counts() == {"active": 2, "inactive": 0}
    confirm = next(
        b.callback_data
        for row in _markup(tg).inline_keyboard
        for b in row
        if b.callback_data and b.callback_data.startswith("c:imp_replace")
    )
    await tg.callback(OWNER_ID, confirm)
    assert ctx.employees.counts() == {"active": 1, "inactive": 1}
    assert len(ctx.employees.all(active=None)) == 2  # deactivated, not deleted


async def test_single_sheet_and_monthly_sheets_still_import(ctx):
    months = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
              "Ноябрь", "Декабрь"]  # fmt: skip
    sheets = {m: [HDR, [f"Сотрудник Месяц{'абвгдежзиклм'[i]}", f"05.{i + 1:02d}.1990"]] for i, m in enumerate(months)}
    result = await ctx.importer.parse(make_workbook(sheets), ctx.delivery.now_local().date())
    assert len(result.records) == 12 and len(result.sheets_used) == 12
    one = await ctx.importer.parse(
        make_workbook({"Лист1": [HDR, ["Один Лист", "01.01.1990"]]}), local(2026, 1, 1).date()
    )
    assert len(one.records) == 1


# --------------------------------------------------------------------------- employee database reset


def _seed(ctx) -> dict[str, int]:
    emp = add_employee(ctx, "Удаляемый Сотрудник", 10, 12)
    add_employee(ctx, "Второй Сотрудник", 11, 12)
    ctx.deliveries.ensure(emp, "2026-12-10")
    ctx.admins.add(ADMIN, OWNER_ID)
    ctx.prefs.set_language(ADMIN, "uz")
    ctx.settings.set("send_time", "08:30")
    ctx.settings.set("message_language", "ru_uz")
    ctx.settings.set("auto_enabled", "1")
    ctx.db.execute(
        "INSERT INTO birthday_images(file_id, file_unique_id, added_by, added_at) VALUES('f', 'u', ?, '2026-01-01')",
        (OWNER_ID,),
    )
    ctx.audit.log(OWNER_ID, "earlier_action")
    old_backup = ctx.backups.create("manual")
    return {"emp": emp, "audit": _count(ctx, "audit_log"), "backup": old_backup.name}


async def _reset_via_bot(tg: TG, user_id: int = OWNER_ID) -> None:
    await tg.callback(user_id, Dbm(act="home").pack())
    await tg.callback(user_id, Dbm(act="ask1").pack())
    await tg.callback(user_id, _dbm_button(tg, "ask2"))
    await tg.callback(user_id, _dbm_button(tg, "run"))


async def test_reset_clears_employees_and_preserves_everything_else(tg, ctx):
    seed = _seed(ctx)
    await _reset_via_bot(tg)
    assert _count(ctx, "employees") == 0
    assert _count(ctx, "deliveries") == 0
    assert _count(ctx, "import_batches") == 0
    # preserved
    assert ctx.settings.group_chat_id == GROUP_ID
    assert ctx.admins.is_admin(ADMIN)
    assert ctx.prefs.language(ADMIN) == "uz"
    assert ctx.settings.get("send_time") == "08:30"
    assert ctx.settings.get("message_language") == "ru_uz"
    assert _count(ctx, "birthday_images") == 1
    assert _count(ctx, "audit_log") > seed["audit"]  # nothing removed, the reset itself is audited
    assert seed["backup"] in {b.name for b in ctx.backups.list()}
    assert ctx.gemini.model == "gemini-test"
    # scheduled congratulations are off until HR imports a new list
    assert not ctx.settings.get_bool("auto_enabled")
    assert ctx.audit.recent(5)[0]["action"] == "employee_reset"
    assert t("ru", "db_cleared", employees=2, deliveries=1, batches=0, backup="x")[:25] in tg.session.texts()[-1]


async def test_reset_creates_a_valid_backup_with_the_deleted_data(tg, ctx):
    _seed(ctx)
    await _reset_via_bot(tg)
    backup = next(b for b in ctx.backups.list() if b.reason == "pre_reset")
    assert verify_backup_file(backup.path) and ctx.backups.checksum_ok(backup)
    conn = sqlite3.connect(f"file:{backup.path.as_posix()}?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 1
    finally:
        conn.close()
    # recovery: restoring the backup brings the employees back
    ctx.backups.restore(backup.name)
    assert _count(ctx, "employees") == 2


@pytest.mark.parametrize("user_id", [ADMIN, STRANGER])
async def test_unauthorized_users_cannot_reset(tg, ctx, user_id):
    _seed(ctx)
    await tg.callback(user_id, Dbm(act="home").pack())
    await tg.callback(user_id, Dbm(act="ask1").pack())
    # even with a token issued to the owner, another user's press is refused
    token = ctx.reset.issue_token(OWNER_ID, step=2)
    from birthday_bot.bot.callbacks import now_minutes

    await tg.callback(user_id, Dbm(act="run", tok=token, ts=now_minutes()).pack())
    assert _count(ctx, "employees") == 2
    refusals = {t(lang, key) for lang in ("ru", "uz") for key in ("access_denied", "err_expired")}
    assert tg.session.alerts() and set(tg.session.alerts()) <= refusals
    assert ctx.settings.get_bool("auto_enabled")


async def test_admin_does_not_see_database_management(tg, ctx):
    ctx.admins.add(ADMIN, OWNER_ID)
    await tg.callback(ADMIN, Set(act="home").pack())
    labels = [b.text for row in _markup(tg).inline_keyboard for b in row]
    assert t("ru", "set_database") not in labels


async def test_reset_requires_both_confirmations(tg, ctx):
    from birthday_bot.bot.callbacks import now_minutes

    _seed(ctx)
    await tg.callback(OWNER_ID, Dbm(act="ask1").pack())
    first = Dbm.unpack(_dbm_button(tg, "ask2"))
    assert _count(ctx, "employees") == 2  # the first dialog changes nothing
    # replaying the first-step token against the final step is refused
    await tg.callback(OWNER_ID, Dbm(act="run", tok=first.tok, ts=now_minutes()).pack())
    assert _count(ctx, "employees") == 2
    # a made-up token is refused
    await tg.callback(OWNER_ID, Dbm(act="run", tok="deadbeef", ts=now_minutes()).pack())
    assert _count(ctx, "employees") == 2
    # an expired final button is refused
    await tg.callback(OWNER_ID, Dbm(act="ask1").pack())
    await tg.callback(OWNER_ID, _dbm_button(tg, "ask2"))
    final = Dbm.unpack(_dbm_button(tg, "run"))
    await tg.callback(OWNER_ID, Dbm(act="run", tok=final.tok, ts=now_minutes() - 60).pack())
    assert _count(ctx, "employees") == 2
    # cancel invalidates the dialog
    await tg.callback(OWNER_ID, Dbm(act="cancel").pack())
    await tg.callback(OWNER_ID, Dbm(act="run", tok=final.tok, ts=now_minutes()).pack())
    assert _count(ctx, "employees") == 2
    assert ctx.settings.get_bool("auto_enabled")


async def test_failed_reset_is_rolled_back(tg, ctx, monkeypatch):
    _seed(ctx)

    def boom() -> None:
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(ctx.employees, "bump_revision", boom)  # fails inside the delete transaction
    await _reset_via_bot(tg)
    assert _count(ctx, "employees") == 2
    assert _count(ctx, "deliveries") == 1
    assert ctx.settings.get_bool("auto_enabled")  # previous state restored
    assert t("ru", "err_reset_failed") in tg.session.texts()[-1]
    assert ctx.audit.recent(5)[0]["action"] == "employee_reset_failed"


async def test_reset_aborts_without_a_backup(ctx, monkeypatch):
    _seed(ctx)

    def no_backup(reason: str):
        raise OSError("no space left on device")

    monkeypatch.setattr(ctx.backups, "create", no_backup)
    token = ctx.reset.issue_token(OWNER_ID, step=2)
    with pytest.raises(ResetError) as exc:
        await ctx.reset.reset(OWNER_ID, token)
    assert exc.value.code == "reset_backup_failed"
    assert _count(ctx, "employees") == 2
    assert ctx.settings.get_bool("auto_enabled")


async def test_reset_invalidates_pending_import_previews(tg, ctx):
    _seed(ctx)
    plan = await _plan(ctx, [["Новый Человек", "01.01.1990"]], "merge")
    await _reset_via_bot(tg)
    from birthday_bot.services.importer import ImportError_

    with pytest.raises(ImportError_):
        await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert _count(ctx, "employees") == 0


# --------------------------------------------------------------------------- upgrade from 2.0.1


def _make_v201_database(path) -> None:
    """A database exactly as v2.0.1 left it: schema version 1 with linking data."""
    db = Database(path)
    db.open()
    migrate(db, MIGRATIONS[:1])
    now = "2026-12-01T00:00:00+00:00"
    for i, (name, key, day) in enumerate([("Иванова Мария", "иванова мария", 10), ("Петров Олег", "петров олег", 10)]):
        db.execute(
            """INSERT INTO employees(id, full_name, name_key, greeting_name, birth_month, birth_day, source,
               created_at, updated_at) VALUES(?,?,?,?,12,?,'import',?,?)""",
            (i + 1, name, key, name.split()[1], day, now, now),
        )
    db.execute(
        "INSERT INTO telegram_links(employee_id, telegram_user_id, linked_via, linked_at) VALUES(1, 555, 'code', ?)",
        (now,),
    )
    db.execute(
        """INSERT INTO registration_codes(employee_id, code_hash, created_by, created_at, expires_at)
           VALUES(2, 'hash', ?, ?, ?)""",
        (OWNER_ID, now, now),
    )
    # Petrov had no Telegram account: v2.0.1 deferred his congratulation as "unlinked".
    db.execute(
        """INSERT INTO deliveries(employee_id, occasion_date, year, status, status_reason, notified_reason,
           next_attempt_at, created_at, updated_at) VALUES(2, '2026-12-10', 2026, 'deferred', 'unlinked',
           'unlinked', '2026-12-10T05:00:00+00:00', ?, ?)""",
        (now, now),
    )
    # A congratulation from last year must stay in the history.
    db.execute(
        """INSERT INTO deliveries(employee_id, occasion_date, year, status, created_at, updated_at, sent_at)
           VALUES(1, '2025-12-10', 2025, 'sent', ?, ?, ?)""",
        (now, now, now),
    )
    for key, value in (("unlinked_alert_days", "7"), ("group_chat_id", str(GROUP_ID)), ("send_time", "09:00")):
        db.execute("INSERT INTO settings(key, value, updated_at) VALUES(?,?,?)", (key, value, now))
    db.close()


async def test_upgrade_from_v201_is_safe(tmp_path, config, gateway, clock):
    path = config.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    _make_v201_database(path)
    db = Database(path)
    db.open()
    assert current_version(db) == 1
    backups = BackupService(db, config.backup_dir, clock, config.timezone_name)
    taken = []

    def backup_before_migration(_pending) -> None:  # same hook as birthday_bot.__main__
        if has_user_data(db):
            taken.append(backups.create("pre_migration"))

    assert migrate(db, before=backup_before_migration) == [2]
    assert current_version(db) == 2
    # verified pre-migration backup still holds the removed linking data (documented recovery path)
    (pre,) = taken
    assert verify_backup_file(pre.path)
    conn = sqlite3.connect(f"file:{pre.path.as_posix()}?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM telegram_links").fetchone()[0] == 1
    finally:
        conn.close()
    # employees, history and settings preserved; obsolete tables and settings gone
    tables = {r[0] for r in db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not {"telegram_links", "registration_codes"} & tables
    assert db.scalar("SELECT COUNT(*) FROM employees") == 2
    assert db.scalar("SELECT status FROM deliveries WHERE year=2025") == "sent"
    assert db.scalar("SELECT value FROM settings WHERE key='unlinked_alert_days'") is None
    assert db.scalar("SELECT value FROM settings WHERE key='send_time'") == "09:00"
    assert db.scalar("SELECT action FROM audit_log WHERE action='schema_migration'") == "schema_migration"
    # the delivery that waited for a Telegram link is now simply sent
    ctx = build_context(config, db, gateway, clock=clock, gemini=GeminiClient("", "m", 5, 0))
    ctx.delivery.pause = 0
    ctx.settings.set("auto_enabled", "1")
    clock.set(local(2026, 12, 10, 9, 5))
    await ctx.delivery.tick()
    texts = [text for _, text in gateway.group_messages]
    assert len(texts) == 2 and any("Олег" in x for x in texts) and any("Мария" in x for x in texts)
    # running the migrations again is a no-op
    assert migrate(db) == []
    db.close()
