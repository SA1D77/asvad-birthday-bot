"""Owner-only "Clear employee database" (Settings -> Database management).

Order of operations, each step guarding the next:

1. Scheduled congratulations are switched off (``auto_enabled = 0``) so nothing is
   published from a half-cleared list.
2. A backup is created and verified (integrity check + checksum, ``BackupService.create``)
   and then re-opened to confirm it really contains the rows about to be deleted.
3. One transaction deletes employees, their delivery records (history *and* pending
   deliveries), import history and - for databases that still have them - the obsolete
   Telegram link and registration-code tables. Any error rolls everything back.
4. Pending import previews are invalidated and the employee revision is bumped, so stale
   buttons (old previews, employee cards, delivery cards) can no longer act on deleted data.

Untouched: owners/administrators, the corporate group, Gemini configuration (environment),
language and scheduling settings, birthday images, existing backups and the audit log.

If anything fails before the commit, the previous ``auto_enabled`` value is restored and
the database is exactly as before. Recovery after a completed reset: restore the
``pre_reset`` backup from the Backups menu.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..clock import Clock, iso
from ..db import Database
from ..repositories import AuditRepo, EmployeeRepo, raise_id_floors
from .backup import BackupService
from .importer import ImportService
from .settings import SettingsService

LOG = logging.getLogger(__name__)
# Tables that may still exist in databases created before v2.1.0 (dropped by migration 2).
_OBSOLETE_TABLES = ("registration_codes", "telegram_links")


class ResetError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ResetSummary:
    employees: int
    active: int
    deliveries: int
    pending_deliveries: int
    import_batches: int
    revision: int = 0

    @property
    def inactive(self) -> int:
        return self.employees - self.active

    @property
    def counts(self) -> tuple[int, int, int]:
        return (self.employees, self.deliveries, self.import_batches)


@dataclass(frozen=True)
class ResetOutcome:
    summary: ResetSummary
    backup_file: str
    auto_was_enabled: bool


class EmployeeResetService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        settings: SettingsService,
        employees: EmployeeRepo,
        audit: AuditRepo,
        backups: BackupService,
        importer: ImportService,
        delivery_lock: asyncio.Lock,
    ) -> None:
        self.db, self.clock, self.settings = db, clock, settings
        self.employees, self.audit, self.backups, self.importer = employees, audit, backups, importer
        self.delivery_lock = delivery_lock
        self._tokens: dict[int, tuple[int, str]] = {}  # user -> (confirmation step, token)
        self._lock = asyncio.Lock()

    # ---- confirmation tokens ------------------------------------------------
    def issue_token(self, user_id: int, step: int) -> str:
        """A single-use token for confirmation ``step`` (1 or 2) of this owner's dialog.

        Issuing a token replaces any earlier one, so an old button (or a first-step token
        replayed against the final step) is rejected.
        """
        token = secrets.token_hex(4)
        self._tokens[user_id] = (step, token)
        return token

    def token_valid(self, user_id: int, token: str, step: int) -> bool:
        expected = self._tokens.get(user_id)
        return expected is not None and expected[0] == step and secrets.compare_digest(expected[1], token)

    def revoke_token(self, user_id: int) -> None:
        self._tokens.pop(user_id, None)

    # ---- summary ------------------------------------------------------------
    def summary(self) -> ResetSummary:
        row = self.db.fetchone(
            """SELECT
                 (SELECT COUNT(*) FROM employees) AS employees,
                 (SELECT COUNT(*) FROM employees WHERE is_active = 1) AS active,
                 (SELECT COUNT(*) FROM deliveries) AS deliveries,
                 (SELECT COUNT(*) FROM deliveries
                   WHERE status IN ('pending', 'awaiting_approval', 'approved', 'deferred')) AS pending,
                 (SELECT COUNT(*) FROM import_batches) AS batches"""
        )
        assert row is not None
        return ResetSummary(
            employees=int(row["employees"]),
            active=int(row["active"]),
            deliveries=int(row["deliveries"]),
            pending_deliveries=int(row["pending"]),
            import_batches=int(row["batches"]),
            revision=self.employees.revision(),
        )

    # ---- reset --------------------------------------------------------------
    async def reset(self, actor_id: int, token: str) -> ResetOutcome:
        if not self.token_valid(actor_id, token, step=2):
            raise ResetError("reset_expired")
        self.revoke_token(actor_id)  # single use, even if the reset fails below
        # No import is applied and no congratulation is processed while the reset runs.
        async with self._lock, self.importer.apply_lock, self.delivery_lock:
            before = self.summary()
            auto_was_enabled = self.settings.get_bool("auto_enabled")
            with self.db.transaction():
                self.settings.set("auto_enabled", "0", actor_id)
                self.audit.log(actor_id, "employee_reset_started", auto_was_enabled=auto_was_enabled)
            try:
                info = await asyncio.to_thread(self.backups.create, "pre_reset")
                self._check_backup(info.path, before)
            except Exception as exc:
                self._abort(actor_id, auto_was_enabled, "backup")
                raise ResetError("reset_backup_failed") from exc
            try:
                self._clear(actor_id, before, info.name)
            except ResetError as exc:
                LOG.warning("Employee database reset aborted before commit (%s); nothing was deleted", exc.code)
                self._abort(actor_id, auto_was_enabled, exc.code)
                raise
            except Exception as exc:
                LOG.exception("Employee database reset failed; transaction rolled back")
                self._abort(actor_id, auto_was_enabled, "clear")
                raise ResetError("reset_failed") from exc
        dropped = self.importer.invalidate_all("cancelled")
        LOG.warning(
            "Employee database cleared by an owner: %s employees, %s delivery records (backup %s)",
            before.employees,
            before.deliveries,
            info.name,
        )
        if dropped:
            LOG.info("%s pending import preview(s) invalidated by the reset", dropped)
        return ResetOutcome(before, info.name, auto_was_enabled)

    def _check_backup(self, path: Path, expected: ResetSummary) -> None:
        """The verified backup must really contain what is about to be deleted."""
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            employees = int(conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0])
            deliveries = int(conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0])
        finally:
            conn.close()
        if (employees, deliveries) != (expected.employees, expected.deliveries):
            raise ResetError("reset_backup_mismatch")

    def _clear(self, actor_id: int, before: ResetSummary, backup_name: str) -> None:
        with self.db.transaction() as conn:
            # The data being cleared must be exactly the data in the verified backup: a manual edit
            # made while the backup was written aborts the reset (nothing is deleted).
            now = self.summary()
            if now.counts != before.counts or now.revision != before.revision:
                raise ResetError("reset_state_changed")
            raise_id_floors(self.db, iso(self.clock.now()))  # ids of deleted rows are never reused
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "registration_codes" in tables:
                conn.execute("DELETE FROM registration_codes")
            if "telegram_links" in tables:
                conn.execute("DELETE FROM telegram_links")
            conn.execute("DELETE FROM deliveries")  # references employees: delete first
            conn.execute("DELETE FROM employees")
            conn.execute("DELETE FROM import_batches")
            self.employees.bump_revision()  # stale import previews and cards stop working
            after = self.summary()
            if after.employees or after.deliveries or after.import_batches:
                raise ResetError("reset_failed")  # verified before commit
            self.audit.log(
                actor_id,
                "employee_reset",
                "employees",
                employees=before.employees,
                deliveries=before.deliveries,
                import_batches=before.import_batches,
                backup=backup_name,
            )

    def _abort(self, actor_id: int, auto_was_enabled: bool, stage: str) -> None:
        with self.db.transaction():
            if auto_was_enabled:
                self.settings.set("auto_enabled", "1", actor_id)
            self.audit.log(actor_id, "employee_reset_failed", stage=stage)
