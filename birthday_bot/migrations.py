"""Versioned schema migrations.

Each migration runs in its own transaction and is recorded in
``schema_migrations``. Migration 1 also converts the legacy v1 schema
(single-file ``bot.py``: ``employees(id TEXT, name, month, day, dept, role)``,
``settings``, ``deliveries``) so existing installations keep their employee list
and do not re-congratulate people already congratulated this year.
"""

from __future__ import annotations

import calendar
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from .db import Database
from .names import derive_greeting_name, name_key, normalize_display_name

LOG = logging.getLogger(__name__)

SCHEMA_V1 = [
    """CREATE TABLE employees(
        id INTEGER PRIMARY KEY,
        full_name TEXT NOT NULL CHECK(length(full_name) BETWEEN 2 AND 120),
        name_key TEXT NOT NULL,
        greeting_name TEXT NOT NULL CHECK(length(greeting_name) BETWEEN 1 AND 60),
        birth_month INTEGER NOT NULL CHECK(birth_month BETWEEN 1 AND 12),
        birth_day INTEGER NOT NULL CHECK(birth_day BETWEEN 1 AND 31),
        is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1)),
        source TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('manual', 'import', 'legacy')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        deactivated_at TEXT
    )""",
    "CREATE UNIQUE INDEX ux_employees_identity ON employees(name_key, birth_month, birth_day)",
    "CREATE INDEX ix_employees_birthday ON employees(birth_month, birth_day, is_active)",
    "CREATE INDEX ix_employees_name_key ON employees(name_key)",
    """CREATE TABLE telegram_links(
        employee_id INTEGER PRIMARY KEY REFERENCES employees(id) ON DELETE CASCADE,
        telegram_user_id INTEGER NOT NULL UNIQUE CHECK(telegram_user_id > 0),
        linked_via TEXT NOT NULL CHECK(linked_via IN ('code', 'admin')),
        linked_by INTEGER,
        linked_at TEXT NOT NULL,
        membership_status TEXT NOT NULL DEFAULT 'unknown'
            CHECK(membership_status IN ('member', 'not_member', 'unknown')),
        membership_checked_at TEXT
    )""",
    """CREATE TABLE registration_codes(
        id INTEGER PRIMARY KEY,
        employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
        code_hash TEXT NOT NULL UNIQUE,
        created_by INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        used_at TEXT,
        used_by INTEGER,
        revoked_at TEXT
    )""",
    "CREATE INDEX ix_registration_codes_employee ON registration_codes(employee_id)",
    """CREATE TABLE admins(
        telegram_user_id INTEGER PRIMARY KEY CHECK(telegram_user_id > 0),
        added_by INTEGER NOT NULL,
        added_at TEXT NOT NULL,
        note TEXT
    )""",
    """CREATE TABLE user_prefs(
        telegram_user_id INTEGER PRIMARY KEY,
        language TEXT NOT NULL DEFAULT 'ru' CHECK(language IN ('ru', 'uz'))
    )""",
    """CREATE TABLE settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        updated_by INTEGER
    )""",
    """CREATE TABLE deliveries(
        id INTEGER PRIMARY KEY,
        employee_id INTEGER NOT NULL REFERENCES employees(id),
        occasion_date TEXT NOT NULL,
        year INTEGER NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'pending', 'awaiting_approval', 'approved', 'deferred', 'sending',
            'sent', 'uncertain', 'failed', 'skipped', 'cancelled')),
        status_reason TEXT,
        message_text TEXT,
        message_language TEXT,
        text_source TEXT CHECK(text_source IN ('ai', 'fallback', 'manual', 'legacy') OR text_source IS NULL),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT,
        approval_requested_at TEXT,
        approved_by INTEGER,
        notified_reason TEXT,
        chat_id INTEGER,
        telegram_message_id INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        sent_at TEXT
    )""",
    "CREATE UNIQUE INDEX ux_deliveries_employee_year ON deliveries(employee_id, year)",
    "CREATE INDEX ix_deliveries_date_status ON deliveries(occasion_date, status)",
    """CREATE TABLE import_batches(
        id INTEGER PRIMARY KEY,
        uploaded_by INTEGER NOT NULL,
        file_name TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('previewed', 'applied', 'cancelled', 'failed', 'expired')),
        stats_json TEXT NOT NULL DEFAULT '{}',
        backup_file TEXT,
        created_at TEXT NOT NULL,
        finished_at TEXT
    )""",
    """CREATE TABLE audit_log(
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        actor_id INTEGER,
        action TEXT NOT NULL,
        target TEXT,
        details TEXT
    )""",
    "CREATE INDEX ix_audit_log_at ON audit_log(at)",
    """CREATE TABLE birthday_images(
        id INTEGER PRIMARY KEY,
        file_id TEXT NOT NULL,
        file_unique_id TEXT NOT NULL UNIQUE,
        added_by INTEGER NOT NULL,
        added_at TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1))
    )""",
]

_LEGACY_SETTING_MAP = {
    "group": "group_chat_id",
    "enabled": "auto_enabled",
    "time": "send_time",
    "lang": "message_language",
}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_legacy(conn: sqlite3.Connection) -> None:
    """Copy data from the v1 single-file bot schema into the new tables."""
    now = _now()
    id_map: dict[str, int] = {}
    for row in conn.execute("SELECT id, name, month, day FROM legacy_employees"):
        display = normalize_display_name(row["name"])
        key = name_key(display)
        month, day = int(row["month"]), int(row["day"])
        if len(display) < 2 or not 1 <= month <= 12 or not 1 <= day <= 31:
            LOG.warning("Skipping invalid legacy employee row during migration")
            continue
        existing = conn.execute(
            "SELECT id FROM employees WHERE name_key=? AND birth_month=? AND birth_day=?", (key, month, day)
        ).fetchone()
        if existing:
            id_map[row["id"]] = existing[0]
            continue
        cur = conn.execute(
            """INSERT INTO employees(full_name, name_key, greeting_name, birth_month, birth_day,
               source, created_at, updated_at) VALUES(?,?,?,?,?,'legacy',?,?)""",
            (display, key, derive_greeting_name(display)[:60], month, day, now, now),
        )
        id_map[row["id"]] = int(cur.lastrowid or 0)

    if "legacy_deliveries" in _tables(conn):
        for row in conn.execute("SELECT employee_id, year, status, updated FROM legacy_deliveries"):
            new_id = id_map.get(row["employee_id"])
            if new_id is None:
                continue
            emp = conn.execute("SELECT birth_month, birth_day FROM employees WHERE id=?", (new_id,)).fetchone()
            year = int(row["year"])
            month, day = emp[0], emp[1]
            if month == 2 and day == 29 and not calendar.isleap(year):
                day = 28
            status = "sent" if row["status"] == "sent" else "uncertain"
            conn.execute(
                """INSERT OR IGNORE INTO deliveries(employee_id, occasion_date, year, status, status_reason,
                   text_source, created_at, updated_at, sent_at) VALUES(?,?,?,?,?,'legacy',?,?,?)""",
                (
                    new_id,
                    f"{year:04d}-{month:02d}-{day:02d}",
                    year,
                    status,
                    "legacy_import",
                    row["updated"] or now,
                    now,
                    row["updated"] if status == "sent" else None,
                ),
            )

    if "legacy_settings" in _tables(conn):
        for row in conn.execute("SELECT key, value FROM legacy_settings"):
            new_key = _LEGACY_SETTING_MAP.get(row["key"])
            if new_key:
                value = row["value"]
                if new_key == "auto_enabled":
                    value = "1" if value == "1" else "0"
                conn.execute(
                    "INSERT OR REPLACE INTO settings(key, value, updated_at) VALUES(?,?,?)", (new_key, value, now)
                )
    for table in ("legacy_employees", "legacy_deliveries", "legacy_settings"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def migration_1(conn: sqlite3.Connection) -> None:
    tables = _tables(conn)
    legacy = "employees" in tables and "dept" in _table_columns(conn, "employees")
    if legacy:
        conn.execute("ALTER TABLE employees RENAME TO legacy_employees")
        if "deliveries" in tables:
            conn.execute("ALTER TABLE deliveries RENAME TO legacy_deliveries")
        if "settings" in tables:
            conn.execute("ALTER TABLE settings RENAME TO legacy_settings")
    for statement in SCHEMA_V1:
        conn.execute(statement)
    if legacy:
        _migrate_legacy(conn)


# Linking-era bookkeeping that no longer has any meaning (v2.1.0).
OBSOLETE_SETTINGS = ("unlinked_alert_days", "last_unlinked_digest_date")


def migration_2(conn: sqlite3.Connection) -> None:
    """v2.1.0: employees are no longer linked to Telegram accounts.

    Drops ``telegram_links`` and ``registration_codes`` (employee <-> Telegram account data and
    one-time registration codes). Employees, delivery history, settings, administrators, images,
    import history and the audit log are untouched. ``migrate()`` runs this only after a verified
    ``pre_migration`` backup (see ``__main__``); restoring that backup together with v2.0.1 is the
    documented way back (DEPLOY_RU.md).
    """
    tables = _tables(conn)
    removed: dict[str, int] = {}
    if "telegram_links" in tables:
        removed["telegram_links"] = int(conn.execute("SELECT COUNT(*) FROM telegram_links").fetchone()[0])
    if "registration_codes" in tables:
        removed["registration_codes"] = int(conn.execute("SELECT COUNT(*) FROM registration_codes").fetchone()[0])
    conn.execute("DROP TABLE IF EXISTS registration_codes")
    conn.execute("DROP TABLE IF EXISTS telegram_links")
    conn.execute("DELETE FROM settings WHERE key IN (?, ?)", OBSOLETE_SETTINGS)
    # Deliveries that were waiting for a Telegram link / group membership are ordinary pending ones now.
    conn.execute(
        """UPDATE deliveries SET status_reason=NULL, notified_reason=NULL, next_attempt_at=NULL
           WHERE status='deferred' AND (status_reason IN ('unlinked', 'not_member')
                                        OR status_reason LIKE 'membership_%')"""
    )
    conn.execute(
        "INSERT INTO audit_log(at, actor_id, action, target, details) VALUES(?,?,?,?,?)",
        (_now(), None, "schema_migration", "v2", json.dumps({"removed_rows": removed})),
    )


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


MIGRATIONS: list[Migration] = [
    Migration(1, "initial schema (+ legacy v1 conversion)", migration_1),
    Migration(2, "remove employee Telegram linking (v2.1.0)", migration_2),
]


def current_version(db: Database) -> int:
    db.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations("
        "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    return int(db.scalar("SELECT COALESCE(MAX(version), 0) FROM schema_migrations") or 0)


def pending_migrations(db: Database, migrations: list[Migration] | None = None) -> list[Migration]:
    version = current_version(db)
    return [m for m in (migrations or MIGRATIONS) if m.version > version]


def has_user_data(db: Database) -> bool:
    tables = {r[0] for r in db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    return "employees" in tables and bool(db.scalar("SELECT 1 FROM employees LIMIT 1"))


def migrate(
    db: Database,
    migrations: list[Migration] | None = None,
    before: Callable[[list[Migration]], None] | None = None,
) -> list[int]:
    """Apply pending migrations; ``before`` is called first (used to take a backup)."""
    todo = pending_migrations(db, migrations)
    if not todo:
        return []
    if before is not None:
        before(todo)
    applied: list[int] = []
    for migration in todo:
        with db.transaction() as conn:
            migration.apply(conn)
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES(?,?,?)",
                (migration.version, migration.name, _now()),
            )
        LOG.info("Applied database migration %s", migration.version)
        applied.append(migration.version)
    return applied
