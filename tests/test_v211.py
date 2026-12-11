"""Acceptance and regression tests for 2.1.1 (all data is synthetic).

The structure of the synthetic workbook mirrors the production problem: one general sheet with 75
people, twelve monthly sheets with 42, 33 people in both, 84 distinct people in total.
"""

from __future__ import annotations

import io
from datetime import date

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetFile, SendMessage
from google.genai import errors as genai_errors
from openpyxl import Workbook

from birthday_bot.bot.callbacks import Dbm, Gm, Grp, Ntf, Set, now_minutes
from birthday_bot.bot.handlers.status import status_text
from birthday_bot.bot.readiness import assess, auto_enable_problems
from birthday_bot.i18n import t
from birthday_bot.models import DeliveryStatus as S
from birthday_bot.repositories import next_row_id
from birthday_bot.services.excel_parser import analyze_workbook
from birthday_bot.services.gemini import GeminiClient, classify_error
from birthday_bot.services.importer import ImportError_, file_digest
from birthday_bot.services.telegram_gateway import AmbiguousDeliveryError, GroupCheck, NotDeliveredError
from birthday_bot.services.telegram_retry import ApiHealth, SafeRetryMiddleware
from examples.make_mixed_sheets import MONTHLY_COUNTS, build
from tests.conftest import GROUP_ID, OWNER_ID, add_employee, local, make_workbook
from tests.tg_harness import TG

TODAY = date(2026, 12, 10)
HDR = ["№", "ФИО", "год.рождения", "месяц.рождения", "Подразделение", "Должность", "Номер Телефона"]


@pytest.fixture(scope="module")
def mixed() -> bytes:
    return build()


@pytest.fixture
def tg(ctx):
    return TG(ctx)


async def run_import(ctx, data: bytes, source: str, mode: str, *, user: int = OWNER_ID, hidden: bool = False):
    analysis = await ctx.importer.analyze(data, TODAY)
    session = ctx.importer.open_session(analysis, user, "staff.xlsx", file_digest(data))
    session.include_hidden = hidden
    ctx.importer.choose_source(session, source)
    plan = ctx.importer.plan_session(session, mode)
    outcome = await ctx.importer.apply(plan.batch_id, user, plan.token)
    return plan, outcome


def _analyze(data: bytes, today: date = TODAY):
    return analyze_workbook(data, max_bytes=5 * 1024 * 1024, today=today)


def wb_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# =========================================================================== A. worksheet analysis


def test_synthetic_production_structure_counts(mixed):
    a = _analyze(mixed, today=TODAY)
    assert a.recommended() == "monthly"
    monthly, general, both = (a.select_source(s) for s in ("monthly", "general", "all"))
    assert len(monthly.records) == 42
    assert len(general.records) == 75
    assert len(both.records) == 84
    assert len(both.duplicates) == 33  # people present on both kinds of sheets
    assert not both.conflicts and not both.errors
    per_month = [len(a.sheets[i].records) for i in a.monthly()]
    assert per_month == MONTHLY_COUNTS  # the empty month (April) is a valid, empty sheet
    assert {s.header_row for s in a.sheets if s.records} == {4}  # merged title rows above the header


def test_recommendation_is_never_applied_automatically(mixed):
    a = _analyze(mixed, today=TODAY)
    # parse_workbook (legacy API) keeps its old meaning; the bot never uses it for imports.
    assert a.recommended() == "monthly"
    assert len(a.select_source("all").records) == 84


def test_single_sheet_workbook_has_no_recommendation():
    data = make_workbook({"S": [HDR, [1, "Иванова Анна Сергеевна", "05.03.1990", 3, "", "", ""]]})
    a = _analyze(data, today=TODAY)
    assert a.recommended() is None
    assert len(a.all_usable()) == 1


def test_conflict_in_unselected_sheet_does_not_block_selected_source(mixed):
    wb = Workbook()
    ws = wb.active
    ws.title = "Лист1"
    ws.append(HDR)
    ws.append([1, "Петров Пётр Петрович", "05.03.1990", 3, "", "", ""])
    ws2 = wb.create_sheet("марта")
    ws2.append(HDR)
    ws2.append([1, "Петров Пётр Петрович", "07.03.1990", 3, "", "", ""])  # conflicting date
    a = _analyze(wb_bytes(wb), today=TODAY)
    assert a.select_source("all").conflicts  # combining the sheets conflicts
    assert not a.select_source("monthly").conflicts  # each source alone is clean
    assert not a.select_source("general").conflicts


@pytest.mark.parametrize(
    ("birth", "month", "code"),
    [("05.03.1990", 4, "date_month_conflict"), ("05.03.1990", 3, None), (3, 3, "date_incomplete")],
)
def test_birth_and_month_columns_are_cross_checked(birth, month, code):
    data = make_workbook({"S": [HDR, [1, "Каримов Алишер Рустамович", birth, month, "", "", ""]]})
    result = _analyze(data, today=TODAY).select_source("all")
    codes = [e.code for e in result.errors]
    if code is None:
        assert not codes and len(result.records) == 1
    else:
        assert code in codes and not result.records


def test_excel_serial_dates_and_footers():
    wb = Workbook()
    ws = wb.active
    ws.title = "Лист1"
    ws.append(HDR)
    ws.append([1, "Юсупова Дилноза Анваровна", date(1991, 7, 14), 7, "", "", ""])
    ws.append([None, "Итого: 1", None, None, None, None, None])
    result = _analyze(wb_bytes(wb), today=TODAY).select_source("all")
    assert [(r.day, r.month) for r in result.records] == [(14, 7)]
    assert not result.errors


def test_month_sheet_mismatch_is_a_warning():
    data = make_workbook({"марта": [HDR, [1, "Абдуллаев Бобур Шухратович", "05.04.1990", 4, "", "", ""]]})
    result = _analyze(data, today=TODAY).select_source("all")
    assert len(result.records) == 1
    assert "sheet_month_mismatch" in {w.code for w in result.warnings}


# =========================================================================== B. hidden data


def _hidden_workbook() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Лист1"
    ws.append(HDR)
    ws.append([1, "Видимая Анна Сергеевна", "05.03.1990", 3, "", "", ""])
    ws.append([2, "Скрытая Строка Петровна", "06.03.1990", 3, "", "", ""])
    ws.row_dimensions[3].hidden = True
    hidden = wb.create_sheet("Архив")
    hidden.sheet_state = "veryHidden"
    hidden.append(HDR)
    hidden.append([1, "Архивный Сотрудник Иванович", "07.03.1990", 3, "", "", ""])
    return wb_bytes(wb)


def test_hidden_sheets_and_rows_are_excluded_by_default():
    a = _analyze(_hidden_workbook(), today=TODAY)
    default = a.select_source("all")
    assert [r.full_name for r in default.records] == ["Видимая Анна Сергеевна"]
    assert default.hidden_rows == 1
    assert a.hidden_sheets and a.has_hidden_data
    included = a.select(a.all_usable(include_hidden=True), include_hidden=True)
    assert len(included.records) == 3
    assert included.hidden_included and included.needs_acknowledgement
    assert "sheet_hidden_included" in {w.code for w in included.warnings}


def test_filter_with_criteria_and_no_hidden_rows_is_uncertain():
    wb = Workbook()
    ws = wb.active
    ws.title = "Лист1"
    ws.append(HDR)
    ws.append([1, "Фильтров Алексей Игоревич", "05.03.1990", 3, "", "", ""])
    ws.auto_filter.ref = "A1:G2"
    ws.auto_filter.add_filter_column(1, ["Кто-то другой"])
    result = _analyze(wb_bytes(wb), today=TODAY).select_source("all")
    assert result.filter_uncertain and result.needs_acknowledgement


# =========================================================================== C. merge / replace exactness


@pytest.mark.parametrize(("source", "expected"), [("monthly", 42), ("general", 75), ("all", 84)])
async def test_replace_from_84_gives_exact_count(ctx, mixed, source, expected):
    _, first = await run_import(ctx, mixed, "all", "merge")
    assert first.active == 84  # the production situation
    plan, outcome = await run_import(ctx, mixed, source, "replace")
    assert plan.expected_active == expected
    assert outcome.active == expected
    assert ctx.employees.counts()["active"] == expected
    assert outcome.active + outcome.inactive == 84  # nobody is deleted, only deactivated


async def test_reimporting_same_source_changes_nothing(ctx, mixed):
    await run_import(ctx, mixed, "monthly", "replace")
    plan, outcome = await run_import(ctx, mixed, "monthly", "merge")
    assert plan.change_count == 0
    assert (outcome.added, outcome.updated, outcome.reactivated, outcome.deactivated) == (0, 0, 0, 0)
    assert ctx.employees.counts()["active"] == 42


async def test_monthly_then_general_merge_restores_84(ctx, mixed):
    await run_import(ctx, mixed, "monthly", "replace")
    _, outcome = await run_import(ctx, mixed, "general", "merge")
    assert outcome.active == 84


async def test_inactive_employee_with_changed_date_is_reactivated(ctx):
    emp = add_employee(ctx, "Рахимова Гульнора Бахтияровна", 1, 2)
    ctx.employees.set_active(emp, False)
    data = make_workbook({"S": [HDR, [1, "Рахимова Гульнора Бахтияровна", "03.04.1990", 4, "", "", ""]]})
    plan, outcome = await run_import(ctx, data, "all", "merge")
    assert plan.expected_active == 1
    e = ctx.employees.get(emp)
    assert e.is_active and (e.birth_day, e.birth_month) == (3, 4)
    assert outcome.active == 1


async def test_ambiguous_namesakes_block_replace(ctx):
    add_employee(ctx, "Соколов Иван Петрович", 1, 1)
    add_employee(ctx, "Соколов Иван Петрович", 2, 2)
    data = make_workbook({"S": [HDR, [1, "Соколов Иван Петрович", "03.03.1990", 3, "", "", ""]]})
    with pytest.raises(ImportError_) as exc:
        await run_import(ctx, data, "all", "replace")
    assert exc.value.code == "replace_ambiguous"
    assert ctx.employees.counts()["active"] == 2


async def test_edit_during_backup_makes_plan_stale(ctx, mixed, monkeypatch):
    await run_import(ctx, mixed, "all", "merge")
    analysis = await ctx.importer.analyze(mixed, TODAY)
    session = ctx.importer.open_session(analysis, OWNER_ID, "x.xlsx", file_digest(mixed))
    ctx.importer.choose_source(session, "monthly")
    plan = ctx.importer.plan_session(session, "replace")
    original = ctx.backups.create

    def create_and_edit(reason):
        info = original(reason)
        ctx.employees.bump_revision()  # an administrator edits someone while the backup is written
        return info

    monkeypatch.setattr(ctx.backups, "create", create_and_edit)
    with pytest.raises(ImportError_) as exc:
        await ctx.importer.apply(plan.batch_id, OWNER_ID, plan.token)
    assert exc.value.code == "import_stale"
    assert ctx.employees.counts()["active"] == 84


async def test_count_mismatch_rolls_back(ctx, mixed, monkeypatch):
    await run_import(ctx, mixed, "all", "merge")
    analysis = await ctx.importer.analyze(mixed, TODAY)
    session = ctx.importer.open_session(analysis, OWNER_ID, "x.xlsx", file_digest(mixed))
    ctx.importer.choose_source(session, "monthly")
    plan = ctx.importer.plan_session(session, "replace")
    plan.missing = plan.missing[:-1]  # simulate a planning bug: one deactivation is lost
    with pytest.raises(ImportError_) as exc:
        await ctx.importer.apply(plan.batch_id, OWNER_ID, plan.token)
    assert exc.value.code == "import_count_mismatch"
    assert ctx.employees.counts()["active"] == 84  # rolled back


async def test_plan_is_single_use_and_bound_to_token_and_user(ctx, mixed):
    analysis = await ctx.importer.analyze(mixed, TODAY)
    session = ctx.importer.open_session(analysis, OWNER_ID, "x.xlsx", file_digest(mixed))
    ctx.importer.choose_source(session, "monthly")
    plan = ctx.importer.plan_session(session, "merge")
    with pytest.raises(ImportError_):
        await ctx.importer.apply(plan.batch_id, OWNER_ID + 1, plan.token)  # another admin
    with pytest.raises(ImportError_):
        await ctx.importer.apply(plan.batch_id, OWNER_ID, "forged")
    await ctx.importer.apply(plan.batch_id, OWNER_ID, plan.token)
    with pytest.raises(ImportError_):
        await ctx.importer.apply(plan.batch_id, OWNER_ID, plan.token)  # replay
    assert ctx.employees.counts()["active"] == 42


# =========================================================================== D. bot import flow


async def test_bot_analysis_offers_sources_and_recommends_monthly(tg, mixed):
    await tg.document(OWNER_ID, mixed)
    _, _, text = tg.screen()
    assert "42" in text and "75" in text and "84" in text
    assert tg.has_button("src", "monthly") and tg.has_button("src", "general") and tg.has_button("src", "all")
    assert not tg.has_button("mode", "merge")  # nothing is chosen for the administrator


async def test_bot_replace_with_monthly_from_84(tg, ctx, mixed):
    await run_import(ctx, mixed, "all", "merge")
    await tg.import_file(OWNER_ID, mixed, source="monthly", mode="replace")
    await tg.press(OWNER_ID, "ask")
    await tg.press(OWNER_ID, "confirm")
    assert ctx.employees.counts()["active"] == 42
    assert any("42" in text for text in tg.session.texts()[-2:])


async def test_old_source_buttons_stop_working_after_a_new_choice(tg, ctx, mixed):
    await tg.document(OWNER_ID, mixed)
    old_all = tg.button("src", "all")
    await tg.press(OWNER_ID, "src", "monthly")
    await tg.press(OWNER_ID, "mode", "merge")
    await tg.callback(OWNER_ID, old_all)  # stale token
    assert tg.session.alerts()[-1] in {t("ru", "err_expired"), t("ru", "import_err_import_expired")}
    await tg.press(OWNER_ID, "apply")
    assert ctx.employees.counts()["active"] == 42


async def test_unauthorized_user_cannot_press_import_buttons(tg, ctx, mixed):
    await tg.document(OWNER_ID, mixed)
    await tg.press(OWNER_ID, "src", "monthly")
    await tg.press(OWNER_ID, "mode", "merge")
    apply = tg.button("apply")
    await tg.callback(999_999, apply)
    assert ctx.employees.counts()["active"] == 0


async def test_network_error_after_commit_is_reported_and_not_reapplied(tg, ctx, mixed):
    await tg.document(OWNER_ID, mixed)
    await tg.press(OWNER_ID, "src", "monthly")
    await tg.press(OWNER_ID, "mode", "merge")
    apply = tg.button("apply")
    message_id, _, _ = tg.screen()
    tg.session.fail_when(
        lambda m: isinstance(m, EditMessageText), TelegramNetworkError(method=GetFile(file_id="x"), message="timeout")
    )
    await tg.callback(OWNER_ID, apply, message_id=message_id)
    assert ctx.employees.counts()["active"] == 42  # committed exactly once
    assert any(t("ru", "done_but_message_failed")[:20] in x for x in tg.session.texts())
    tg.session.fail_when(lambda m: False, RuntimeError())
    await tg.callback(OWNER_ID, apply, message_id=message_id)  # the user presses again
    assert ctx.employees.counts()["active"] == 42
    assert ctx.db.scalar("SELECT COUNT(*) FROM import_batches WHERE status='applied'") == 1


async def test_report_list_and_files(tg, ctx, mixed):
    await tg.document(OWNER_ID, mixed)
    await tg.press(OWNER_ID, "src", "all")
    await tg.press(OWNER_ID, "mode", "merge")
    await tg.press(OWNER_ID, "list", "0")
    assert tg.has_button("list", "1")  # 84 rows -> several pages
    await tg.press(OWNER_ID, "pv")
    await tg.press(OWNER_ID, "report")
    await tg.press(OWNER_ID, "xlsx")
    names = [getattr(c, "document", None) for c in tg.session.calls]
    assert sum(1 for n in names if n is not None) == 2
    assert ctx.employees.counts()["active"] == 0  # previews never write


# =========================================================================== E. reset


async def test_reset_never_reuses_ids_and_reports_result(tg, ctx, mixed):
    await run_import(ctx, mixed, "all", "merge")
    max_before = ctx.db.scalar("SELECT MAX(id) FROM employees")
    await tg.callback(OWNER_ID, Dbm(act="home").pack())
    _, _, text = tg.screen()
    assert "84" in text
    await tg.callback(OWNER_ID, Dbm(act="ask1").pack())
    await tg.callback(OWNER_ID, tg.button("ask2", prefix="m"))
    await tg.callback(OWNER_ID, tg.button("run", prefix="m"))
    assert ctx.employees.counts() == {"active": 0, "inactive": 0}
    assert next_row_id(ctx.db, "employees") > max_before
    new_id = add_employee(ctx, "Новый Сотрудник Тестович", 1, 1)
    assert new_id > max_before  # a stale card for an old id can never point to a new person
    assert any("Автоматические поздравления выключены" in x for x in tg.session.texts())


async def test_reset_aborts_if_data_changes_during_backup(ctx, monkeypatch):
    add_employee(ctx, "Первый Сотрудник Тестович", 1, 1)
    token = ctx.reset.issue_token(OWNER_ID, 2)
    original = ctx.backups.create

    def create_and_edit(reason):
        info = original(reason)
        add_employee(ctx, "Второй Сотрудник Тестович", 2, 2)
        return info

    monkeypatch.setattr(ctx.backups, "create", create_and_edit)
    from birthday_bot.services.employee_reset import ResetError

    with pytest.raises(ResetError) as exc:
        await ctx.reset.reset(OWNER_ID, token)
    assert exc.value.code in {"reset_state_changed", "reset_backup_mismatch"}
    assert ctx.employees.counts()["active"] == 2


# =========================================================================== F. Telegram network handling


async def test_network_error_in_handler_gives_friendly_message_without_owner_alert(tg, ctx, gateway):
    tg.session.fail_when(
        lambda m: isinstance(m, EditMessageText), TelegramNetworkError(method=GetFile(file_id="x"), message="timeout")
    )
    await tg.callback(OWNER_ID, Set(act="home").pack())  # the screen edit fails with a network error
    assert tg.session.texts()[-1] == t("ru", "err_telegram_network")
    assert not gateway.direct_messages  # no "handler error" alert to owners for a network blip
    assert sum(ctx.api_health.recent().values()) == 1


async def test_retry_middleware_repeats_only_idempotent_methods():
    calls = []

    async def failing(bot, method):
        calls.append(type(method).__name__)
        raise TelegramNetworkError(method=method, message="ServerDisconnectedError")

    async def no_sleep(_):
        return None

    health = ApiHealth()
    mw = SafeRetryMiddleware(health, sleep=no_sleep)
    with pytest.raises(TelegramNetworkError):
        await mw(failing, None, AnswerCallbackQuery(callback_query_id="1"))  # type: ignore[arg-type]
    assert calls.count("AnswerCallbackQuery") == 3
    with pytest.raises(TelegramNetworkError):
        await mw(failing, None, SendMessage(chat_id=1, text="x"))  # type: ignore[arg-type]
    assert calls.count("SendMessage") == 1  # never re-sent: it may have been delivered
    assert sum(health.recent().values()) == 4


# =========================================================================== G. delivery safety


async def test_employee_deactivated_during_generation_is_not_congratulated(ctx, gateway, clock, fake_generate):
    emp = add_employee(ctx, "Каримова Нилуфар Алишеровна", 10, 12)
    ctx.settings.set("auto_enabled", "1")
    clock.set(local(2026, 12, 10, 9, 5))

    async def generate_and_deactivate(*args, **kwargs):
        ctx.employees.set_active(emp, False)  # an administrator deactivates them meanwhile
        return await fake_generate(*args, **kwargs)

    ctx.gemini._generate = generate_and_deactivate  # noqa: SLF001 - test seam
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    d = ctx.deliveries.for_employee_year(emp, 2026)
    assert d is None or d.status in (S.SKIPPED, S.CANCELLED)


async def test_invalid_image_falls_back_to_text_and_disables_image(ctx, gateway, clock):
    add_employee(ctx, "Каримова Нилуфар Алишеровна", 10, 12)
    ctx.images.add("bad-file-id", "u1", OWNER_ID)
    image_id = int(ctx.images.active()[0]["id"])
    ctx.settings.set("images_enabled", "1")
    ctx.settings.set("auto_enabled", "1")
    gateway.send_errors = [NotDeliveredError("bad_image", retryable=False)]
    clock.set(local(2026, 12, 10, 9, 5))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1
    assert not any(int(r["id"]) == image_id for r in ctx.images.active())


async def test_uncertain_photo_is_never_followed_by_text(ctx, gateway, clock):
    emp = add_employee(ctx, "Каримова Нилуфар Алишеровна", 10, 12)
    ctx.images.add("file-id", "u2", OWNER_ID)
    ctx.settings.set("images_enabled", "1")
    ctx.settings.set("auto_enabled", "1")
    gateway.send_errors = [AmbiguousDeliveryError("timeout")]
    clock.set(local(2026, 12, 10, 9, 5))
    await ctx.delivery.tick()
    assert gateway.group_messages == [] and gateway.photos == []
    assert ctx.deliveries.for_employee_year(emp, 2026).status == S.UNCERTAIN


# =========================================================================== H. Gemini


class ApiErr(genai_errors.APIError):
    def __init__(self, code: int, body: dict) -> None:
        super().__init__(code, body)


def _quota_body(quota_id: str, value: str = "20", retry: str | None = None) -> dict:
    details: list[dict] = [
        {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": quota_id, "quotaValue": value, "quotaDimensions": {"model": "m"}}],
        }
    ]
    if retry:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry})
    return {
        "error": {
            "code": 429,
            "message": "Resource has been exhausted",
            "status": "RESOURCE_EXHAUSTED",
            "details": details,
        }
    }


@pytest.mark.parametrize(
    ("err", "kind", "retryable"),
    [
        (ApiErr(429, _quota_body("GenerateRequestsPerMinutePerProjectPerModel", retry="12s")), "rate_limited", True),
        (ApiErr(429, _quota_body("GenerateRequestsPerDayPerProjectPerModel")), "quota_exhausted", False),
        (ApiErr(429, _quota_body("GenerateRequestsPerDayPerProjectPerModel-FreeTier", value="0")), "quota_zero", False),
        (
            ApiErr(403, {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}}),
            "permission_denied",
            False,
        ),
        (
            ApiErr(400, {"error": {"code": 400, "message": "API key not valid", "status": "INVALID_ARGUMENT"}}),
            "invalid_credentials",
            False,
        ),
        (ApiErr(400, {"error": {"code": 400, "message": "x", "status": "FAILED_PRECONDITION"}}), "billing", False),
        (ApiErr(402, {"error": {"code": 402, "message": "payment required"}}), "billing", False),
        (
            ApiErr(404, {"error": {"code": 404, "message": "model not found", "status": "NOT_FOUND"}}),
            "model_unavailable",
            False,
        ),
        (ApiErr(503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}}), "server_error", True),
        (TimeoutError(), "timeout", True),
    ],
)
def test_gemini_structured_classification(err, kind, retryable):
    e = classify_error(err)
    assert (e.kind, e.retryable) == (kind, retryable)
    assert "key" not in e.detail.lower() or kind == "invalid_credentials"


def test_gemini_retry_delay_is_read_from_details():
    e = classify_error(ApiErr(429, _quota_body("GenerateRequestsPerMinutePerProjectPerModel", retry="12s")))
    assert e.retry_after == 12.0


async def test_gemini_daily_quota_pauses_until_reset_and_blocks_tests():
    now = [0.0]
    err = ApiErr(429, _quota_body("GenerateRequestsPerDayPerProjectPerModel"))
    calls = []

    async def gen(*_a, **_k):
        calls.append(1)
        raise err

    async def no_sleep(_):
        return None

    client = GeminiClient("k", "m", 5, 3, generate_fn=gen, sleep=no_sleep, monotonic=lambda: now[0])
    assert await client.generate_wishes("ru") is None
    assert len(calls) == 1  # never retried
    assert client.pause_remaining > 3600
    result = await client.test_generation("ru")
    assert result.kind == "cooldown" and len(calls) == 1  # the manual test respects the pause


async def test_gemini_connection_check_does_not_generate():
    generated = []

    async def gen(*_a, **_k):
        generated.append(1)
        return "x"

    async def info():
        return {"name": "models/m", "display_name": "M", "actions": ["generateContent"]}

    client = GeminiClient("k", "m", 5, 1, generate_fn=gen, model_info_fn=info)
    result = await client.check_connection()
    assert result.ok and not generated


async def test_gemini_screen_is_owner_only_and_hides_key(tg, ctx):
    ctx.admins.add(4242, OWNER_ID)
    await tg.callback(4242, Gm(act="home").pack())
    assert not tg.session.screens
    await tg.callback(OWNER_ID, Gm(act="home").pack())
    await tg.callback(OWNER_ID, Gm(act="model").pack())
    assert all("test-key" not in x for x in tg.session.texts())


# =========================================================================== I. group, notifications, status


async def test_setgroup_in_another_group_requires_confirmation(tg, ctx, gateway):
    await tg.message(OWNER_ID, "/setgroup", chat_id=GROUP_ID - 5, chat_type="supergroup")
    assert ctx.settings.group_chat_id == GROUP_ID  # unchanged until confirmed
    pending = ctx.settings.get("group_pending")
    minute = int(pending.split("|")[1])
    await tg.callback(OWNER_ID, Grp(act="replace", ts=minute).pack())
    assert ctx.settings.group_chat_id == GROUP_ID - 5
    await tg.callback(OWNER_ID, Grp(act="replace", ts=minute).pack())  # replay does nothing
    assert t("ru", "err_expired") in tg.session.alerts()[-1]


async def test_group_check_failure_keeps_configuration(tg, ctx, gateway):
    gateway.group_check = GroupCheck(False, False, "api_unavailable")
    await tg.callback(OWNER_ID, Set(act="group_check").pack())
    assert ctx.settings.group_chat_id == GROUP_ID


async def test_group_test_message_needs_confirmation_and_is_marked(tg, ctx, gateway):
    await tg.callback(OWNER_ID, Grp(act="ask_test").pack())
    assert gateway.group_messages == []
    await tg.callback(OWNER_ID, Grp(act="test", ts=now_minutes()).pack())
    assert len(gateway.group_messages) == 1
    assert "🧪" in gateway.group_messages[0][1]


async def test_notification_test_tracks_unreachable_admin(tg, ctx, gateway):
    ctx.admins.add(4242, OWNER_ID)
    gateway.dm_errors[4242] = NotDeliveredError("chat_not_found", retryable=False)
    await tg.callback(OWNER_ID, Ntf(act="test", uid=4242).pack())
    assert ctx.notifier.state(4242) == "unreachable:chat_not_found"
    assert "4242" in status_text(ctx, "ru")
    gateway.dm_errors.pop(4242)
    await tg.callback(OWNER_ID, Ntf(act="test", uid=4242).pack())
    assert ctx.notifier.state(4242) == "ok"


async def test_auto_enable_validation(ctx, gateway):
    blocking, _ = await auto_enable_problems(ctx)
    assert "auto_err_employees" in blocking  # Gemini is never required
    add_employee(ctx, "Тестов Тест Тестович", 1, 1)
    gateway.group_check = GroupCheck(False, False, "api_unavailable")
    blocking, warnings = await auto_enable_problems(ctx)
    assert not blocking and "auto_warn_group_unverified" in warnings
    gateway.group_check = GroupCheck(False, False, "bot_cannot_post")
    blocking, _ = await auto_enable_problems(ctx)
    assert "group_problem_bot_cannot_post" in blocking


async def test_auto_toggle_refuses_without_employees(tg, ctx):
    await tg.callback(OWNER_ID, Set(act="toggle", val="auto_enabled").pack())
    assert not ctx.settings.get_bool("auto_enabled")
    assert t("ru", "auto_err_employees") in tg.session.texts()[-1]


def test_readiness_states(ctx):
    assert assess(ctx).state == "not_configured"
    add_employee(ctx, "Тестов Тест Тестович", 1, 1)
    assert assess(ctx).state == "auto_disabled"
    ctx.settings.set("auto_enabled", "1")
    assert assess(ctx).state in ("ready", "fallback")
    text = status_text(ctx, "ru")
    assert "test-key" not in text and "Готов" in text
