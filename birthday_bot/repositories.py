"""Data access objects. All SQL uses bound parameters (no string interpolation of input)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .clock import Clock, iso
from .db import Database
from .models import Delivery, DeliveryStatus, Employee, Membership
from .names import name_key

_EMP_SELECT = """SELECT e.*, l.telegram_user_id, l.membership_status, l.membership_checked_at
FROM employees e LEFT JOIN telegram_links l ON l.employee_id = e.id"""


class DuplicateEmployeeError(ValueError):
    pass


class LinkConflictError(ValueError):
    """The employee or the Telegram account is already linked elsewhere."""


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class AuditRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    def log(self, actor_id: int | None, action: str, target: str | None = None, **details: Any) -> None:
        """Record an administrative action. ``details`` must not contain secrets."""
        self.db.execute(
            "INSERT INTO audit_log(at, actor_id, action, target, details) VALUES(?,?,?,?,?)",
            (
                iso(self.clock.now()),
                actor_id,
                action,
                target,
                json.dumps(details, ensure_ascii=False) if details else None,
            ),
        )

    def recent(self, limit: int = 20, offset: int = 0) -> list[sqlite3.Row]:
        return self.db.fetchall("SELECT * FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))


class EmployeeRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    # ---- reads -----------------------------------------------------------
    def get(self, employee_id: int) -> Employee | None:
        row = self.db.fetchone(_EMP_SELECT + " WHERE e.id = ?", (employee_id,))
        return Employee.from_row(row) if row else None

    def find_by_identity(self, key: str, month: int, day: int) -> Employee | None:
        row = self.db.fetchone(
            _EMP_SELECT + " WHERE e.name_key=? AND e.birth_month=? AND e.birth_day=?", (key, month, day)
        )
        return Employee.from_row(row) if row else None

    def find_by_name_key(self, key: str) -> list[Employee]:
        return [Employee.from_row(r) for r in self.db.fetchall(_EMP_SELECT + " WHERE e.name_key=?", (key,))]

    def all(self, *, active: bool | None = True) -> list[Employee]:
        where = "" if active is None else f" WHERE e.is_active = {1 if active else 0}"
        return [Employee.from_row(r) for r in self.db.fetchall(_EMP_SELECT + where + " ORDER BY e.full_name")]

    def page(self, *, kind: str, offset: int, limit: int) -> tuple[list[Employee], int]:
        """kind: all | unlinked | not_member | inactive."""
        where = {
            "all": "e.is_active = 1",
            "unlinked": "e.is_active = 1 AND l.telegram_user_id IS NULL",
            "not_member": "e.is_active = 1 AND l.telegram_user_id IS NOT NULL AND l.membership_status != 'member'",
            "inactive": "e.is_active = 0",
        }[kind]
        total = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM employees e LEFT JOIN telegram_links l ON l.employee_id=e.id WHERE "  # noqa: S608
                + where  # fixed whitelist above, never user input
            )
        )
        rows = self.db.fetchall(
            _EMP_SELECT + " WHERE " + where + " ORDER BY e.full_name LIMIT ? OFFSET ?", (limit, offset)
        )
        return [Employee.from_row(r) for r in rows], total

    def search(self, query: str, limit: int = 20) -> list[Employee]:
        key = name_key(query)
        if len(key) < 2:
            return []
        rows = self.db.fetchall(
            _EMP_SELECT + " WHERE e.name_key LIKE ? ESCAPE '\\' ORDER BY e.is_active DESC, e.full_name LIMIT ?",
            (f"%{_like_escape(key)}%", limit),
        )
        return [Employee.from_row(r) for r in rows]

    def birthdays_on(self, month: int, day: int) -> list[Employee]:
        rows = self.db.fetchall(
            _EMP_SELECT + " WHERE e.is_active=1 AND e.birth_month=? AND e.birth_day=? ORDER BY e.full_name",
            (month, day),
        )
        return [Employee.from_row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        row = self.db.fetchone(
            """SELECT
                 SUM(e.is_active) AS active,
                 SUM(CASE WHEN e.is_active=1 AND l.telegram_user_id IS NOT NULL THEN 1 ELSE 0 END) AS linked,
                 SUM(CASE WHEN e.is_active=1 AND l.telegram_user_id IS NULL THEN 1 ELSE 0 END) AS unlinked,
                 SUM(CASE WHEN e.is_active=1 AND l.membership_status='member' THEN 1 ELSE 0 END) AS members,
                 SUM(CASE WHEN e.is_active=0 THEN 1 ELSE 0 END) AS inactive
               FROM employees e LEFT JOIN telegram_links l ON l.employee_id = e.id"""
        )
        assert row is not None
        return {k: int(row[k] or 0) for k in ("active", "linked", "unlinked", "members", "inactive")}

    # ---- writes ----------------------------------------------------------
    def add(self, full_name: str, greeting_name: str, month: int, day: int, source: str = "manual") -> int:
        now = iso(self.clock.now())
        try:
            cur = self.db.execute(
                """INSERT INTO employees(full_name, name_key, greeting_name, birth_month, birth_day, source,
                   created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)""",
                (full_name, name_key(full_name), greeting_name, month, day, source, now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateEmployeeError(full_name) from exc
        self.bump_revision()
        return int(cur.lastrowid or 0)

    def update(
        self,
        employee_id: int,
        *,
        full_name: str | None = None,
        greeting_name: str | None = None,
        month: int | None = None,
        day: int | None = None,
    ) -> None:
        current = self.get(employee_id)
        if current is None:
            raise KeyError(employee_id)
        new_name = full_name if full_name is not None else current.full_name
        try:
            self.db.execute(
                """UPDATE employees SET full_name=?, name_key=?, greeting_name=?, birth_month=?, birth_day=?,
                   updated_at=? WHERE id=?""",
                (
                    new_name,
                    name_key(new_name),
                    greeting_name if greeting_name is not None else current.greeting_name,
                    month if month is not None else current.birth_month,
                    day if day is not None else current.birth_day,
                    iso(self.clock.now()),
                    employee_id,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateEmployeeError(new_name) from exc
        self.bump_revision()

    def set_active(self, employee_id: int, active: bool) -> None:
        now = iso(self.clock.now())
        self.db.execute(
            "UPDATE employees SET is_active=?, deactivated_at=?, updated_at=? WHERE id=?",
            (1 if active else 0, None if active else now, now, employee_id),
        )
        self.bump_revision()

    def bump_revision(self) -> None:
        self.db.execute(
            """INSERT INTO settings(key, value, updated_at) VALUES('employees_revision', '1', ?)
               ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1, updated_at = excluded.updated_at""",
            (iso(self.clock.now()),),
        )

    def revision(self) -> int:
        return int(self.db.scalar("SELECT value FROM settings WHERE key='employees_revision'") or 0)


class LinkRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    def by_user(self, telegram_user_id: int) -> sqlite3.Row | None:
        return self.db.fetchone("SELECT * FROM telegram_links WHERE telegram_user_id=?", (telegram_user_id,))

    def by_employee(self, employee_id: int) -> sqlite3.Row | None:
        return self.db.fetchone("SELECT * FROM telegram_links WHERE employee_id=?", (employee_id,))

    def link(self, employee_id: int, telegram_user_id: int, via: str, by: int | None) -> None:
        if self.by_employee(employee_id) is not None:
            raise LinkConflictError("employee_already_linked")
        if self.by_user(telegram_user_id) is not None:
            raise LinkConflictError("user_already_linked")
        try:
            self.db.execute(
                """INSERT INTO telegram_links(employee_id, telegram_user_id, linked_via, linked_by, linked_at)
                   VALUES(?,?,?,?,?)""",
                (employee_id, telegram_user_id, via, by, iso(self.clock.now())),
            )
        except sqlite3.IntegrityError as exc:
            raise LinkConflictError("conflict") from exc

    def unlink(self, employee_id: int) -> bool:
        return self.db.execute("DELETE FROM telegram_links WHERE employee_id=?", (employee_id,)).rowcount > 0

    def set_membership(self, employee_id: int, status: Membership) -> None:
        self.db.execute(
            "UPDATE telegram_links SET membership_status=?, membership_checked_at=? WHERE employee_id=?",
            (status.value, iso(self.clock.now()), employee_id),
        )

    def set_membership_by_user(self, telegram_user_id: int, status: Membership) -> int | None:
        row = self.by_user(telegram_user_id)
        if row is None:
            return None
        self.set_membership(row["employee_id"], status)
        return int(row["employee_id"])

    def linked_active(self) -> list[sqlite3.Row]:
        return self.db.fetchall(
            """SELECT l.* FROM telegram_links l JOIN employees e ON e.id = l.employee_id
               WHERE e.is_active = 1 ORDER BY l.employee_id"""
        )


class AdminRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    def is_admin(self, user_id: int) -> bool:
        return self.db.fetchone("SELECT 1 FROM admins WHERE telegram_user_id=?", (user_id,)) is not None

    def all(self) -> list[sqlite3.Row]:
        return self.db.fetchall("SELECT * FROM admins ORDER BY added_at")

    def add(self, user_id: int, added_by: int) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO admins(telegram_user_id, added_by, added_at) VALUES(?,?,?)",
            (user_id, added_by, iso(self.clock.now())),
        )
        return cur.rowcount > 0

    def remove(self, user_id: int) -> bool:
        return self.db.execute("DELETE FROM admins WHERE telegram_user_id=?", (user_id,)).rowcount > 0


class PrefsRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def language(self, user_id: int) -> str | None:
        value = self.db.scalar("SELECT language FROM user_prefs WHERE telegram_user_id=?", (user_id,))
        return str(value) if value else None

    def set_language(self, user_id: int, language: str) -> None:
        self.db.execute(
            """INSERT INTO user_prefs(telegram_user_id, language) VALUES(?,?)
               ON CONFLICT(telegram_user_id) DO UPDATE SET language=excluded.language""",
            (user_id, language),
        )


class DeliveryRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    def get(self, delivery_id: int) -> Delivery | None:
        row = self.db.fetchone("SELECT * FROM deliveries WHERE id=?", (delivery_id,))
        return Delivery.from_row(row) if row else None

    def for_employee_year(self, employee_id: int, year: int) -> Delivery | None:
        row = self.db.fetchone("SELECT * FROM deliveries WHERE employee_id=? AND year=?", (employee_id, year))
        return Delivery.from_row(row) if row else None

    def ensure(self, employee_id: int, occasion_date: str) -> Delivery:
        """Create the delivery record for the occasion if missing (idempotent)."""
        now = iso(self.clock.now())
        year = int(occasion_date[:4])
        self.db.execute(
            """INSERT OR IGNORE INTO deliveries(employee_id, occasion_date, year, status, created_at, updated_at)
               VALUES(?,?,?,'pending',?,?)""",
            (employee_id, occasion_date, year, now, now),
        )
        delivery = self.for_employee_year(employee_id, year)
        assert delivery is not None
        return delivery

    def on_date(self, occasion_date: str) -> list[Delivery]:
        rows = self.db.fetchall("SELECT * FROM deliveries WHERE occasion_date=? ORDER BY id", (occasion_date,))
        return [Delivery.from_row(r) for r in rows]

    def with_status(self, statuses: tuple[str, ...]) -> list[Delivery]:
        marks = ",".join("?" for _ in statuses)
        rows = self.db.fetchall(f"SELECT * FROM deliveries WHERE status IN ({marks}) ORDER BY id", statuses)  # noqa: S608
        return [Delivery.from_row(r) for r in rows]

    def recent(self, offset: int, limit: int, problems_only: bool = False) -> tuple[list[Delivery], int]:
        where = "WHERE status IN ('uncertain','failed','skipped','deferred')" if problems_only else ""
        total = int(self.db.scalar(f"SELECT COUNT(*) FROM deliveries {where}"))  # noqa: S608
        rows = self.db.fetchall(
            f"SELECT * FROM deliveries {where} ORDER BY occasion_date DESC, id DESC LIMIT ? OFFSET ?",  # noqa: S608
            (limit, offset),
        )
        return [Delivery.from_row(r) for r in rows], total

    def transition(
        self,
        delivery_id: int,
        *,
        from_statuses: tuple[str, ...],
        to: DeliveryStatus,
        **fields: Any,
    ) -> bool:
        """Atomic compare-and-set state change. Returns False if the state moved meanwhile."""
        allowed = {
            "status_reason",
            "message_text",
            "message_language",
            "text_source",
            "next_attempt_at",
            "approval_requested_at",
            "approved_by",
            "notified_reason",
            "chat_id",
            "telegram_message_id",
            "sent_at",
            "attempts",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown delivery fields: {unknown}")
        sets = ["status=?", "updated_at=?"] + [f"{k}=?" for k in fields]
        params: list[Any] = [to.value, iso(self.clock.now()), *fields.values()]
        marks = ",".join("?" for _ in from_statuses)
        cur = self.db.execute(
            f"UPDATE deliveries SET {', '.join(sets)} WHERE id=? AND status IN ({marks})",  # noqa: S608 - fixed column names
            (*params, delivery_id, *from_statuses),
        )
        return cur.rowcount == 1

    def update_fields(self, delivery_id: int, **fields: Any) -> None:
        allowed = {"notified_reason", "next_attempt_at", "approval_requested_at"}
        if set(fields) - allowed:
            raise ValueError("field not allowed")
        sets = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(
            f"UPDATE deliveries SET {sets}, updated_at=? WHERE id=?",  # noqa: S608
            (*fields.values(), iso(self.clock.now()), delivery_id),
        )

    def last_sent_at(self) -> str | None:
        value = self.db.scalar("SELECT MAX(sent_at) FROM deliveries WHERE status='sent'")
        return str(value) if value else None

    def recent_failures(self, since_iso: str) -> int:
        return int(
            self.db.scalar(
                "SELECT COUNT(*) FROM deliveries WHERE status IN ('uncertain','failed') AND updated_at >= ?",
                (since_iso,),
            )
        )

    def recent_texts(self, limit: int = 30) -> list[str]:
        rows = self.db.fetchall(
            "SELECT message_text FROM deliveries WHERE message_text IS NOT NULL ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [r[0] for r in rows]


class ImportBatchRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    def create(self, uploaded_by: int, file_name: str, stats: dict[str, Any]) -> int:
        cur = self.db.execute(
            "INSERT INTO import_batches(uploaded_by, file_name, status, stats_json, created_at) VALUES(?,?,?,?,?)",
            (uploaded_by, file_name[:120], "previewed", json.dumps(stats, ensure_ascii=False), iso(self.clock.now())),
        )
        return int(cur.lastrowid or 0)

    def finish(
        self, batch_id: int, status: str, stats: dict[str, Any] | None = None, backup_file: str | None = None
    ) -> None:
        if stats is None:
            self.db.execute(
                "UPDATE import_batches SET status=?, finished_at=?, backup_file=COALESCE(?, backup_file) WHERE id=?",
                (status, iso(self.clock.now()), backup_file, batch_id),
            )
        else:
            self.db.execute(
                """UPDATE import_batches SET status=?, finished_at=?, stats_json=?,
                   backup_file=COALESCE(?, backup_file) WHERE id=?""",
                (status, iso(self.clock.now()), json.dumps(stats, ensure_ascii=False), backup_file, batch_id),
            )

    def get(self, batch_id: int) -> sqlite3.Row | None:
        return self.db.fetchone("SELECT * FROM import_batches WHERE id=?", (batch_id,))

    def recent(self, limit: int = 10) -> list[sqlite3.Row]:
        return self.db.fetchall("SELECT * FROM import_batches ORDER BY id DESC LIMIT ?", (limit,))


class ImageRepo:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    def add(self, file_id: str, file_unique_id: str, added_by: int) -> bool:
        cur = self.db.execute(
            """INSERT INTO birthday_images(file_id, file_unique_id, added_by, added_at) VALUES(?,?,?,?)
               ON CONFLICT(file_unique_id) DO UPDATE SET is_active=1, file_id=excluded.file_id""",
            (file_id, file_unique_id, added_by, iso(self.clock.now())),
        )
        return cur.rowcount > 0

    def active(self) -> list[sqlite3.Row]:
        return self.db.fetchall("SELECT * FROM birthday_images WHERE is_active=1 ORDER BY id")

    def deactivate(self, image_id: int) -> bool:
        return self.db.execute("UPDATE birthday_images SET is_active=0 WHERE id=?", (image_id,)).rowcount > 0


__all__ = [
    "AdminRepo",
    "AuditRepo",
    "DeliveryRepo",
    "DeliveryStatus",
    "DuplicateEmployeeError",
    "EmployeeRepo",
    "ImageRepo",
    "ImportBatchRepo",
    "LinkConflictError",
    "LinkRepo",
    "PrefsRepo",
]
