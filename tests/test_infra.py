"""Gateway error classification, config, export, logging redaction, healthcheck and i18n."""

import io
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import GetChatMember, SendMessage
from aiohttp import ClientConnectorError
from openpyxl import load_workbook

from birthday_bot import healthcheck
from birthday_bot.config import ConfigError, load_config
from birthday_bot.db import Database
from birthday_bot.i18n import RU, UZ, t
from birthday_bot.logging_setup import JsonFormatter, RedactingFilter, register_secret
from birthday_bot.migrations import migrate
from birthday_bot.services.export import export_employees, safe_cell
from birthday_bot.services.telegram_gateway import (
    AmbiguousDeliveryError,
    ChatMigratedError,
    NotDeliveredError,
    _classify_send_error,
)
from tests.conftest import FAKE_TOKEN, add_employee

ROOT = Path(__file__).resolve().parents[1]
SEND = SendMessage(chat_id=1, text="x")
GET = GetChatMember(chat_id=1, user_id=2)


# --------------------------------------------------------------------------- gateway


def _network_error(connect: bool) -> TelegramNetworkError:
    err = TelegramNetworkError(method=SEND, message="net")
    if connect:
        conn_key = type("K", (), {"ssl": None, "host": "api.telegram.org", "port": 443})()
        err.original = ClientConnectorError(conn_key, OSError("refused"))  # type: ignore[arg-type]
    else:
        err.original = TimeoutError()
    return err


@pytest.mark.parametrize(
    "exc,expected,detail",
    [
        (TelegramRetryAfter(method=SEND, message="slow", retry_after=7), NotDeliveredError, "rate_limited"),
        (TelegramForbiddenError(method=SEND, message="bot was kicked"), NotDeliveredError, "forbidden"),
        (TelegramBadRequest(method=SEND, message="Bad Request: chat not found"), NotDeliveredError, "chat_not_found"),
        (TelegramBadRequest(method=SEND, message="wrong file identifier"), NotDeliveredError, "bad_image"),
        (TelegramServerError(method=SEND, message="502"), AmbiguousDeliveryError, "server_error"),
        (RuntimeError("??"), AmbiguousDeliveryError, "unexpected"),
    ],
)
def test_send_error_classification(exc, expected, detail):
    result = _classify_send_error(exc)
    assert isinstance(result, expected)
    assert result.reason == detail


def test_connect_failure_is_safe_to_retry_but_read_timeout_is_ambiguous():
    safe = _classify_send_error(_network_error(connect=True))
    assert isinstance(safe, NotDeliveredError) and safe.retryable
    assert isinstance(_classify_send_error(_network_error(connect=False)), AmbiguousDeliveryError)


def test_migration_error_carries_new_id():
    result = _classify_send_error(TelegramMigrateToChat(method=SEND, message="m", migrate_to_chat_id=-100777))
    assert isinstance(result, ChatMigratedError) and result.new_chat_id == -100777


# --------------------------------------------------------------------------- config


BASE_ENV = {"BOT_TOKEN": FAKE_TOKEN, "OWNER_IDS": "111, 222"}


def test_config_defaults():
    cfg = load_config(dict(BASE_ENV))
    assert cfg.owner_ids == frozenset({111, 222})
    assert cfg.timezone_name == "Asia/Tashkent"
    assert cfg.default_send_time == "09:00"
    assert cfg.default_language == "ru"
    assert cfg.company_name == "ASVAD Logistics"
    assert not cfg.gemini_enabled
    assert str(cfg.db_path).replace("\\", "/") == "/data/birthday.sqlite3"


@pytest.mark.parametrize(
    "override",
    [
        {"BOT_TOKEN": ""},
        {"BOT_TOKEN": "not-a-token"},
        {"OWNER_IDS": ""},
        {"OWNER_IDS": "abc"},
        {"BOT_TIMEZONE": "Mars/Base"},
        {"DEFAULT_SEND_TIME": "25:00"},
        {"DEFAULT_LANGUAGE": "en"},
        {"GEMINI_MODEL": "bad model!"},
        {"LOG_FORMAT": "xml"},
        {"GEMINI_TIMEOUT_SECONDS": "abc"},
    ],
)
def test_config_rejects_invalid_values(override):
    with pytest.raises(ConfigError):
        load_config({**BASE_ENV, **override})


def test_config_error_never_contains_token():
    bad = "123456:" + "A" * 10  # too short to be valid
    with pytest.raises(ConfigError) as info:
        load_config({**BASE_ENV, "BOT_TOKEN": bad})
    assert bad not in str(info.value)


# --------------------------------------------------------------------------- export


@pytest.mark.parametrize("value", ["=1+1", "+cmd", "-2+3", "@SUM(A1)", "\tx", "\r=x"])
def test_formula_injection_neutralised(value):
    assert str(safe_cell(value)).startswith("'")


def test_export_contains_no_years_or_phones(ctx):
    add_employee(ctx, '=HYPERLINK("http://evil")', 3, 4)
    add_employee(ctx, "Обычный Сотрудник", 5, 6)
    data = export_employees(ctx.employees.all(), "ru")
    ws = load_workbook(io.BytesIO(data)).active
    cells = [str(c.value) for row in ws.iter_rows() for c in row if c.value is not None]
    assert any(c.startswith("'=HYPERLINK") for c in cells)
    assert not any(re.search(r"\b(19|20)\d\d\b", c) for c in cells)


# --------------------------------------------------------------------------- logging


def _format(msg, *args, exc=None):
    record = logging.LogRecord("t", logging.ERROR, __file__, 1, msg, args, exc)
    RedactingFilter().filter(record)
    return JsonFormatter().format(record)


def test_logs_redact_tokens_keys_and_codes():
    register_secret("super-secret-gemini-key")
    out = _format("token %s key=%s", FAKE_TOKEN, "super-secret-gemini-key")
    assert FAKE_TOKEN not in out and "super-secret-gemini-key" not in out
    assert FAKE_TOKEN.split(":")[1] not in out


def test_logs_redact_exception_text():
    try:
        raise RuntimeError(f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage failed")
    except RuntimeError:
        import sys

        out = _format("boom", exc=sys.exc_info())
    assert FAKE_TOKEN not in out


# --------------------------------------------------------------------------- healthcheck


def test_healthcheck(tmp_path):
    db = Database(tmp_path / "db.sqlite3")
    db.open()
    migrate(db)
    db.close()
    hb = tmp_path / "heartbeat"
    now = datetime(2026, 12, 10, 4, tzinfo=UTC)
    assert healthcheck.check(hb, tmp_path / "db.sqlite3", now) == (False, "no heartbeat")
    hb.write_text(now.isoformat(), encoding="ascii")
    assert healthcheck.check(hb, tmp_path / "db.sqlite3", now)[0]
    assert not healthcheck.check(hb, tmp_path / "db.sqlite3", now + timedelta(minutes=10))[0]
    assert not healthcheck.check(hb, tmp_path / "missing.sqlite3", now)[0]


async def test_scheduler_writes_heartbeat(ctx):
    ctx.scheduler.write_heartbeat()
    ok, _ = healthcheck.check(ctx.config.heartbeat_path, ctx.config.db_path, ctx.clock.now())
    assert ok


# --------------------------------------------------------------------------- i18n


def test_ru_uz_have_same_keys_and_placeholders():
    assert set(RU) == set(UZ)
    ph = re.compile(r"(?<!\{)\{(\w+)\}(?!\})")
    for key in RU:
        assert set(ph.findall(RU[key])) == set(ph.findall(UZ[key])), key


def test_every_referenced_translation_key_exists():
    pattern = re.compile(r"""\bt\(\s*[\w.]+\s*,\s*["']([a-z0-9_]+)["']""")
    missing = set()
    for path in (ROOT / "birthday_bot").rglob("*.py"):
        for key in pattern.findall(path.read_text(encoding="utf-8")):
            if key not in RU:
                missing.add(f"{path.name}:{key}")
    assert not missing


def test_uzbek_uses_proper_apostrophes():
    bad = [k for k, v in UZ.items() if re.search(r"[oOgG]['`‘’]", v)]
    assert not bad


def test_t_fallbacks():
    assert t("xx", "btn_cancel") == RU["btn_cancel"]
    assert t("ru", "no_such_key", "dflt") == "dflt"


# --------------------------------------------------------------------------- repository hygiene


def test_repository_contains_no_real_secrets():
    token_re = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")
    key_re = re.compile(r"AIza[0-9A-Za-z_-]{35}")
    offenders = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in {".py", ".md", ".yml", ".yaml", ".toml", ".txt", ".example"}:
            continue
        if any(p in path.parts for p in (".venv", "venv", ".git", "__pycache__")):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if key_re.search(text) or (token_re.search(text) and path.name != "conftest.py"):
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders


def test_dynamic_translation_keys_exist():
    from birthday_bot.bot.handlers.settings import INPUTS
    from birthday_bot.models import DeliveryStatus

    keys = [f"st_{s.value}" for s in DeliveryStatus]
    keys += [f"source_{s}" for s in ("ai", "fallback", "manual")]
    keys += [f"export_col_{c}" for c in ("name", "greeting", "day", "month", "active")]
    keys += [f"imp_st_{s}" for s in ("previewed", "applied", "cancelled", "failed", "expired")]
    keys += [f"list_title_{k}" for k in ("all", "inactive")]
    keys += [
        f"row_{c}"
        for c in (
            "name_empty",
            "name_too_long",
            "name_has_digits",
            "name_bad_chars",
            "name_too_short",
            "date_incomplete",
            "date_invalid",
            "date_out_of_range",
            "date_implausible_year",
            "conflict_dates",
            "date_missing",
            "duplicate",
            "name_single_word",
            "sheet_hidden_included",
            "sheet_month_mismatch",
            "duplicate_other_sheet",
            "filter_uncertain",
            "date_day_conflict",
            "date_month_conflict",
            "date_year_conflict",
        )
    ]
    keys += [
        f"import_err_{c}"
        for c in (
            "import_expired",
            "import_stale",
            "replace_has_errors",
            "replace_empty",
            "replace_ambiguous",
            "import_count_mismatch",
            "import_backup_failed",
            "import_apply_failed",
            "file_too_large",
            "file_not_xlsx",
            "file_suspicious",
            "file_has_macros",
            "file_corrupt",
            "file_too_many_sheets",
            "file_too_many_rows",
        )
    ]
    keys += [
        f"set_{k}"
        for k in (
            "auto_enabled",
            "send_time",
            "approval_mode",
            "message_language",
            "feb29_policy",
            "recovery_window_hours",
        )
    ]
    keys += [f"input_{k}" for k in INPUTS]
    keys += [f"gemini_{s}" for s in ("disabled", "paused", "error", "ok")]
    keys += [
        f"import_{x}_{m}"
        for x in ("preview_title", "confirm_hint", "mode")
        for m in ("merge", "replace")
        if x != "mode"
    ]
    keys += [f"imp_source_{s}" for s in ("monthly", "general", "all", "custom")]
    keys += [f"imp_mode_name_{m}" for m in ("merge", "replace")]
    keys += [f"imp_sheet_{k}" for k in ("hidden", "empty", "unusable")]
    keys += [
        f"err_{c}"
        for c in (
            "reset_expired",
            "reset_backup_failed",
            "reset_failed",
            "reset_backup_mismatch",
            "reset_state_changed",
        )
    ]
    # v2.1.1 screens
    from birthday_bot.services.gemini import KINDS

    keys += [f"gemini_kind_{k}" for k in (*KINDS, "cooldown")]
    keys += [f"gemini_help_{k}" for k in KINDS]
    keys += [f"ready_{s}" for s in ("ready", "fallback", "auto_disabled", "not_configured", "telegram_problems")]
    keys += ["ready_critical", "ready_missing_group", "ready_missing_employees"]
    keys += [f"auto_err_{k}" for k in ("db", "employees", "schedule", "group")]
    keys += [f"auto_warn_{k}" for k in ("group_unverified", "gemini")]
    keys += [f"tgerr_{k}" for k in ("timeout", "connect_failed", "network", "server_error", "rate_limited")]
    keys += [f"ntf_state_{k}" for k in ("ok", "unknown", "unreachable", "failing")]
    categories = ("chat_not_found", "forbidden", "network", "rate_limited", "other")
    keys += [f"ntf_reason_{k}" for k in categories]
    keys += [f"ntf_test_fail_{k}" for k in categories]
    keys += [f"group_problem_{k}" for k in ("bot_cannot_post", "bot_not_member", "chat_not_found", "chat_migrated")]
    keys += ["group_problem_api_unavailable"]
    keys += [
        f"group_reason_{k}" for k in ("forbidden", "chat_not_found", "no_rights", "rate_limited", "connect_failed")
    ]
    keys += [f"bk_reason_{r}" for r in ("daily", "manual", "pre_import", "pre_restore", "pre_migration", "pre_reset")]
    missing = [k for k in keys if k not in RU]
    assert not missing


def test_source_has_no_invisible_characters():
    invisible = {"\u00a0", "\u200b", "\u2007", "\u202f", "\ufeff"}
    offenders = [
        f"{path.name}:{n}"
        for path in (ROOT / "birthday_bot").rglob("*.py")
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if invisible & set(line)
    ]
    assert not offenders


# --------------------------------------------------------------------------- deployment files


def test_dockerfile_runs_as_non_root_with_healthcheck():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER app" in text
    assert "HEALTHCHECK" in text and "birthday_bot.healthcheck" in text
    assert "EXPOSE" not in text
    assert text.index("USER app") < text.index('CMD ["python", "-m", "birthday_bot"]')


def test_compose_is_hardened_and_keeps_legacy_volume():
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    for needle in (
        "birthday_data:/data",
        "/backups",
        "no-new-privileges:true",
        "cap_drop: [ALL]",
        "restart: unless-stopped",
        "read_only: true",
        "max-size",
    ):
        assert needle in text, needle
    assert "ports:" not in text


def test_env_example_lists_every_config_variable_without_values_for_secrets():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    config_src = (ROOT / "birthday_bot" / "config.py").read_text(encoding="utf-8")
    used = set(re.findall(r'env(?:\.get)?\(\s*"([A-Z_]+)"', config_src)) | set(
        re.findall(r'_int\(env,\s*"([A-Z_]+)"', config_src)
    )
    documented = set(re.findall(r"^([A-Z_]+)=", example, re.M))
    assert used and used <= documented, used - documented
    for secret in ("BOT_TOKEN", "GEMINI_API_KEY", "OWNER_IDS"):
        assert re.search(rf"^{secret}=$", example, re.M)


def test_gitignore_excludes_secrets_and_data():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for needle in (".env", "*.sqlite3", "*.xlsx", "backups/"):
        assert needle in text


def test_sample_workbook_is_fictional_and_imports_cleanly():
    import importlib.util
    from datetime import date

    from birthday_bot.services.excel_parser import parse_workbook

    spec = importlib.util.spec_from_file_location("make_sample", ROOT / "examples" / "make_sample.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data = module.build()
    result = parse_workbook(data, max_bytes=5 * 1024 * 1024, today=date(2026, 12, 10))
    assert len(result.records) == 36
    assert not result.errors and not result.conflicts and not result.duplicates
    assert {r.month for r in result.records} == set(range(1, 13))
    committed = ROOT / "examples" / "sample_employees.xlsx"
    assert committed.exists(), "run: python examples/make_sample.py"
