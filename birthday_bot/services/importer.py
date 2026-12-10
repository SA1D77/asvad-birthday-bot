"""Import workflow: parse -> plan (preview) -> confirm -> transactional apply.

Two clearly separated modes (v2.1.0):

* ``merge``   - add new employees, update birthdays, reactivate returning employees.
  Employees missing from the file are only reported, never changed.
* ``replace`` - the file becomes the complete list of active employees: in addition to
  the merge changes, every active employee missing from the file is *deactivated*
  (never deleted), so their congratulation history keeps preventing duplicates.
  Refused while the file has row errors or conflicts, because a person whose row could
  not be read would otherwise be deactivated by mistake.

Rules for both modes:
* Existing employees are matched by normalized full name (+ birthday when several
  namesakes exist). Matched rows are updated *in place*, so history is preserved.
* Nothing is ever deleted.
* Nothing changes before an explicit confirmation of the previewed plan.
* A verified backup is taken before any change to a non-empty employee table.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ..clock import Clock
from ..db import Database
from ..models import Employee
from ..repositories import AuditRepo, EmployeeRepo, ImportBatchRepo
from .backup import BackupService
from .excel_parser import ParsedRecord, ParseResult, parse_workbook

LOG = logging.getLogger(__name__)
PLAN_TTL_SECONDS = 30 * 60
IMPORT_MODES = ("merge", "replace")


class ImportError_(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DateChange:
    employee_id: int
    full_name: str
    old: tuple[int, int]
    new: tuple[int, int]


@dataclass
class ImportPlan:
    batch_id: int
    user_id: int
    created_monotonic: float
    revision: int
    parse: ParseResult
    mode: str = "merge"
    new: list[ParsedRecord] = field(default_factory=list)
    date_changes: list[tuple[DateChange, ParsedRecord]] = field(default_factory=list)
    reactivate: list[tuple[Employee, ParsedRecord]] = field(default_factory=list)
    unchanged: int = 0
    ambiguous: list[ParsedRecord] = field(default_factory=list)
    missing: list[Employee] = field(default_factory=list)

    @property
    def deactivate(self) -> list[Employee]:
        """Employees this plan deactivates (replace mode only)."""
        return self.missing if self.mode == "replace" else []

    @property
    def change_count(self) -> int:
        return len(self.new) + len(self.date_changes) + len(self.reactivate) + len(self.deactivate)

    @property
    def replace_blocker(self) -> str | None:
        """Why this replace plan must not be applied (an i18n error code), or None."""
        if self.mode != "replace":
            return None
        if not self.parse.records:
            return "replace_empty"
        if self.parse.errors or self.parse.conflicts:
            return "replace_has_errors"
        return None

    def stats(self) -> dict[str, Any]:
        p = self.parse
        return {
            "mode": self.mode,
            "rows": p.rows_seen,
            "valid": len(p.records),
            "errors": len(p.errors),
            "duplicates": len(p.duplicates),
            "conflicts": len(p.conflicts),
            "new": len(self.new),
            "date_changes": len(self.date_changes),
            "reactivated": len(self.reactivate),
            "unchanged": self.unchanged,
            "ambiguous": len(self.ambiguous),
            "missing": len(self.missing),
            "deactivate": len(self.deactivate),
            "sheets_used": len(p.sheets_used),
        }


@dataclass(frozen=True)
class ImportOutcome:
    added: int
    updated: int
    reactivated: int
    deactivated: int
    backup_file: str | None


class ImportService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        employees: EmployeeRepo,
        batches: ImportBatchRepo,
        audit: AuditRepo,
        backups: BackupService,
        max_bytes: int,
    ) -> None:
        self.db, self.clock = db, clock
        self.employees, self.batches, self.audit, self.backups = employees, batches, audit, backups
        self.max_bytes = max_bytes
        self._plans: dict[int, ImportPlan] = {}
        self._lock = asyncio.Lock()
        self.apply_lock = self._lock  # also held by the employee database reset

    async def parse(self, data: bytes, today: date) -> ParseResult:
        # CPU-bound and potentially slow: keep the event loop responsive.
        return await asyncio.to_thread(parse_workbook, data, max_bytes=self.max_bytes, today=today)

    def build_plan(self, parse: ParseResult, user_id: int, file_name: str, mode: str = "merge") -> ImportPlan:
        if mode not in IMPORT_MODES:
            raise ValueError(f"unknown import mode {mode!r}")
        all_employees = self.employees.all(active=None)
        by_key: dict[str, list[Employee]] = {}
        for emp in all_employees:
            by_key.setdefault(_key(emp), []).append(emp)

        plan = ImportPlan(
            batch_id=0,
            user_id=user_id,
            created_monotonic=time.monotonic(),
            revision=self.employees.revision(),
            parse=parse,
            mode=mode,
        )
        matched_ids: set[int] = set()
        for rec in parse.records:
            candidates = by_key.get(rec.name_key, [])
            exact = [e for e in candidates if (e.birth_month, e.birth_day) == (rec.month, rec.day)]
            if exact:
                emp = exact[0]
                matched_ids.add(emp.id)
                if emp.is_active:
                    plan.unchanged += 1
                else:
                    plan.reactivate.append((emp, rec))
            elif len(candidates) == 1:
                emp = candidates[0]
                matched_ids.add(emp.id)
                change = DateChange(emp.id, emp.full_name, (emp.birth_day, emp.birth_month), (rec.day, rec.month))
                plan.date_changes.append((change, rec))
            elif len(candidates) > 1:
                plan.ambiguous.append(rec)  # namesakes; HR must resolve manually
                matched_ids.update(e.id for e in candidates)
            else:
                plan.new.append(rec)
        plan.missing = [e for e in all_employees if e.is_active and e.id not in matched_ids]
        plan.batch_id = self.batches.create(user_id, file_name, plan.stats())
        self._plans[plan.batch_id] = plan
        self._expire_old()
        return plan

    def get_plan(self, batch_id: int, user_id: int) -> ImportPlan:
        self._expire_old()
        plan = self._plans.get(batch_id)
        if plan is None or plan.user_id != user_id:
            raise ImportError_("import_expired")
        return plan

    def cancel(self, batch_id: int, user_id: int) -> None:
        plan = self._plans.get(batch_id)
        if plan is not None and plan.user_id == user_id:
            self._plans.pop(batch_id, None)
            self.batches.finish(batch_id, "cancelled")
            self.audit.log(user_id, "import_cancel", f"batch:{batch_id}")

    def discard(self, batch_id: int, user_id: int, status: str = "failed") -> None:
        """Close a previewed batch that can no longer be confirmed (e.g. its preview failed)."""
        if self._plans.pop(batch_id, None) is not None:
            self.batches.finish(batch_id, status)
            self.audit.log(user_id, f"import_{status}", f"batch:{batch_id}")

    def invalidate_all(self, status: str = "cancelled") -> int:
        """Drop every pending preview (used by the employee database reset)."""
        count = 0
        for batch_id in list(self._plans):
            if self._plans.pop(batch_id, None) is not None:
                self.batches.finish(batch_id, status)
                count += 1
        return count

    def _expire_old(self) -> None:
        now = time.monotonic()
        for batch_id, plan in list(self._plans.items()):
            if now - plan.created_monotonic > PLAN_TTL_SECONDS:
                self._plans.pop(batch_id, None)
                self.batches.finish(batch_id, "expired")

    async def apply(self, batch_id: int, user_id: int) -> ImportOutcome:
        async with self._lock:
            plan = self.get_plan(batch_id, user_id)
            if plan.revision != self.employees.revision():
                self._plans.pop(batch_id, None)
                self.batches.finish(batch_id, "expired")
                raise ImportError_("import_stale")
            if plan.replace_blocker is not None:
                raise ImportError_(plan.replace_blocker)
            if plan.change_count == 0:
                self._plans.pop(batch_id, None)
                self.batches.finish(batch_id, "applied", plan.stats())
                return ImportOutcome(0, 0, 0, 0, None)

            backup_file: str | None = None
            if self.employees.counts()["active"] + self.employees.counts()["inactive"] > 0:
                try:
                    info = await asyncio.to_thread(self.backups.create, "pre_import")
                except Exception as exc:
                    self.batches.finish(batch_id, "failed")
                    raise ImportError_("import_backup_failed") from exc
                backup_file = info.name

            try:
                outcome = self._apply_locked(plan, user_id, backup_file)
            except Exception as exc:
                LOG.exception("Import apply failed; transaction rolled back")
                self.batches.finish(batch_id, "failed", backup_file=backup_file)
                raise ImportError_("import_apply_failed") from exc
            finally:
                self._plans.pop(batch_id, None)
            return outcome

    def _apply_locked(self, plan: ImportPlan, user_id: int, backup_file: str | None) -> ImportOutcome:
        added = updated = reactivated = deactivated = 0
        with self.db.transaction():
            for rec in plan.new:
                self.employees.add(rec.full_name, rec.greeting_name, rec.month, rec.day, source="import")
                added += 1
            for change, rec in plan.date_changes:
                # Keep the id (and therefore the congratulation history); only the date changes.
                self.employees.update(change.employee_id, month=rec.month, day=rec.day)
                updated += 1
            for emp, _rec in plan.reactivate:
                self.employees.set_active(emp.id, True)
                reactivated += 1
            for emp in plan.deactivate:  # replace mode: deactivate, never delete (history is kept)
                self.employees.set_active(emp.id, False)
                deactivated += 1
            stats = plan.stats() | {"deactivated": deactivated}
            self.batches.finish(plan.batch_id, "applied", stats, backup_file)
            self.audit.log(
                user_id,
                "import_apply",
                f"batch:{plan.batch_id}",
                mode=plan.mode,
                added=added,
                updated=updated,
                reactivated=reactivated,
                deactivated=deactivated,
            )
        return ImportOutcome(added, updated, reactivated, deactivated, backup_file)


def _key(emp: Employee) -> str:
    from ..names import name_key

    return name_key(emp.full_name)
