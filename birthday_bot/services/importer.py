"""Import workflow: parse -> plan (preview) -> confirm -> transactional apply.

Rules:
* Existing employees are matched by normalized full name (+ birthday when
  several namesakes exist). Matched rows are updated *in place*, so Telegram
  links and congratulation history are preserved.
* Nothing is ever deleted. Employees missing from the file are only reported;
  deactivating them requires a separate explicit confirmation and is refused
  when the file looks incomplete.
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
MAX_MISSING_DEACTIVATE_RATIO = 0.5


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
    new: list[ParsedRecord] = field(default_factory=list)
    date_changes: list[tuple[DateChange, ParsedRecord]] = field(default_factory=list)
    reactivate: list[tuple[Employee, ParsedRecord]] = field(default_factory=list)
    unchanged: int = 0
    ambiguous: list[ParsedRecord] = field(default_factory=list)
    missing: list[Employee] = field(default_factory=list)

    @property
    def change_count(self) -> int:
        return len(self.new) + len(self.date_changes) + len(self.reactivate)

    def stats(self) -> dict[str, Any]:
        p = self.parse
        return {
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
            "sheets_used": len(p.sheets_used),
        }

    @property
    def can_deactivate_missing(self) -> bool:
        active_total = self.unchanged + len(self.date_changes) + len(self.missing)
        if not self.missing or active_total == 0:
            return False
        return len(self.missing) / active_total <= MAX_MISSING_DEACTIVATE_RATIO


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

    async def parse(self, data: bytes, today: date) -> ParseResult:
        # CPU-bound and potentially slow: keep the event loop responsive.
        return await asyncio.to_thread(parse_workbook, data, max_bytes=self.max_bytes, today=today)

    def build_plan(self, parse: ParseResult, user_id: int, file_name: str) -> ImportPlan:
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

    def _expire_old(self) -> None:
        now = time.monotonic()
        for batch_id, plan in list(self._plans.items()):
            if now - plan.created_monotonic > PLAN_TTL_SECONDS:
                self._plans.pop(batch_id, None)
                self.batches.finish(batch_id, "expired")

    async def apply(self, batch_id: int, user_id: int, *, deactivate_missing: bool = False) -> ImportOutcome:
        async with self._lock:
            plan = self.get_plan(batch_id, user_id)
            if plan.revision != self.employees.revision():
                self._plans.pop(batch_id, None)
                self.batches.finish(batch_id, "expired")
                raise ImportError_("import_stale")
            if deactivate_missing and not plan.can_deactivate_missing:
                raise ImportError_("import_missing_too_many")
            if plan.change_count == 0 and not deactivate_missing:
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
                outcome = self._apply_locked(plan, user_id, deactivate_missing, backup_file)
            except Exception as exc:
                LOG.exception("Import apply failed; transaction rolled back")
                self.batches.finish(batch_id, "failed", backup_file=backup_file)
                raise ImportError_("import_apply_failed") from exc
            finally:
                self._plans.pop(batch_id, None)
            return outcome

    def _apply_locked(
        self, plan: ImportPlan, user_id: int, deactivate_missing: bool, backup_file: str | None
    ) -> ImportOutcome:
        added = updated = reactivated = deactivated = 0
        with self.db.transaction():
            for rec in plan.new:
                self.employees.add(rec.full_name, rec.greeting_name, rec.month, rec.day, source="import")
                added += 1
            for change, rec in plan.date_changes:
                # Keep the id (and therefore Telegram link + history); only the date changes.
                self.employees.update(change.employee_id, month=rec.month, day=rec.day)
                updated += 1
            for emp, _rec in plan.reactivate:
                self.employees.set_active(emp.id, True)
                reactivated += 1
            if deactivate_missing:
                for emp in plan.missing:
                    self.employees.set_active(emp.id, False)
                    deactivated += 1
            stats = plan.stats() | {"deactivated": deactivated}
            self.batches.finish(plan.batch_id, "applied", stats, backup_file)
            self.audit.log(
                user_id,
                "import_apply",
                f"batch:{plan.batch_id}",
                added=added,
                updated=updated,
                reactivated=reactivated,
                deactivated=deactivated,
            )
        return ImportOutcome(added, updated, reactivated, deactivated, backup_file)


def _key(emp: Employee) -> str:
    from ..names import name_key

    return name_key(emp.full_name)
