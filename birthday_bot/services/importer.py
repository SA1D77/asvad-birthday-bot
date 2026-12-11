"""Import workflow: analyze -> choose worksheets -> choose mode -> preview -> confirm -> apply.

v2.1.1: the workbook is first *analyzed* sheet by sheet (``excel_parser.analyze_workbook``).
The administrator then chooses the source explicitly (monthly sheets, a general list, all
sheets or a custom selection); general and monthly sheets are never combined silently.

Two clearly separated modes:

* ``merge``   - add new employees, update birthdays, reactivate returning employees.
  Employees missing from the selection are only reported, never changed.
* ``replace`` - the selected dataset becomes the complete list of active employees: in addition
  to the merge changes, every active employee missing from it is *deactivated* (never deleted),
  so their congratulation history keeps preventing duplicates. Refused while the selection has
  row errors, conflicts or ambiguous namesake matches: the final active list must equal the
  selected dataset exactly, and this is verified inside the transaction before commit.

Rules for both modes:
* Existing employees are matched by normalized full name (+ birthday when several namesakes
  exist). Matched rows are updated *in place*, so history is preserved. A returning (inactive)
  employee whose birthday changed is updated *and* reactivated.
* Nothing is ever deleted. Nothing changes before an explicit confirmation of the previewed plan.
* Every preview is bound to the administrator, the selected source, the mode, the employee data
  revision and a random single-use token; any change of source or mode issues a new token, so an
  older confirmation button can never apply a different plan.
* A verified backup is taken before any change to a non-empty employee table; the data revision is
  checked again inside the write transaction (protects against edits made during the backup).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ..clock import Clock
from ..db import Database
from ..models import Employee
from ..repositories import AuditRepo, EmployeeRepo, ImportBatchRepo
from .backup import BackupService
from .excel_parser import ParsedRecord, ParseResult, WorkbookAnalysis, analyze_workbook, parse_workbook

LOG = logging.getLogger(__name__)
PLAN_TTL_SECONDS = 30 * 60
IMPORT_MODES = ("merge", "replace")
SOURCES = ("monthly", "general", "all", "custom")


def _new_token() -> str:
    return secrets.token_hex(4)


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
    reactivate: bool = False  # the employee was inactive and is in the selected list again


class _CountMismatch(RuntimeError):
    pass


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
    token: str = field(default_factory=_new_token)
    active_before: int = 0
    inactive_before: int = 0
    file_sha256: str = ""

    @property
    def reactivated_total(self) -> int:
        return len(self.reactivate) + sum(1 for c, _ in self.date_changes if c.reactivate)

    @property
    def expected_active(self) -> int:
        """Active employees after applying this plan (verified before commit)."""
        if self.mode == "replace":
            return len(self.parse.records)
        return self.active_before + len(self.new) + self.reactivated_total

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
        if self.ambiguous:
            return "replace_ambiguous"
        return None

    @property
    def needs_confirmation(self) -> bool:
        """A second, explicit confirmation is required (replacement or hidden/uncertain data)."""
        return self.mode == "replace" or self.parse.needs_acknowledgement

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
            "source": p.source,
            "sheets": p.sheets_used[:20],
            "hidden_rows": p.hidden_rows,
            "hidden_included": p.hidden_included,
            "active_before": self.active_before,
            "expected_active": self.expected_active,
            "file_sha256": self.file_sha256,
        }


@dataclass(frozen=True)
class ImportOutcome:
    added: int
    updated: int
    reactivated: int
    deactivated: int
    backup_file: str | None
    active: int = 0
    inactive: int = 0


@dataclass
class ImportSession:
    """An analyzed workbook waiting for the administrator's source and mode choice."""

    id: int  # the import batch id
    user_id: int
    file_name: str
    file_sha256: str
    analysis: WorkbookAnalysis
    created_monotonic: float
    token: str = field(default_factory=_new_token)
    include_hidden: bool = False
    custom: set[int] = field(default_factory=set)
    source: str = ""
    parse: ParseResult | None = None
    previous_upload: str | None = None  # date of an earlier applied import of the same file

    def rotate(self) -> str:
        self.token = _new_token()
        return self.token


def file_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
        self._sessions: dict[int, ImportSession] = {}
        self._lock = asyncio.Lock()
        self.apply_lock = self._lock  # also held by the employee database reset

    async def parse(self, data: bytes, today: date) -> ParseResult:
        # CPU-bound and potentially slow: keep the event loop responsive.
        return await asyncio.to_thread(parse_workbook, data, max_bytes=self.max_bytes, today=today)

    async def analyze(self, data: bytes, today: date) -> WorkbookAnalysis:
        return await asyncio.to_thread(analyze_workbook, data, max_bytes=self.max_bytes, today=today)

    # ---- analysis sessions -------------------------------------------------
    def open_session(self, analysis: WorkbookAnalysis, user_id: int, file_name: str, file_sha256: str) -> ImportSession:
        """Start the source-selection step. The database is not touched (apart from the batch log)."""
        self._expire_old()
        stats = {"stage": "analysis", "sheets_total": len(analysis.sheets), "file_sha256": file_sha256}
        batch_id = self.batches.create(user_id, file_name, stats)
        session = ImportSession(batch_id, user_id, file_name, file_sha256, analysis, time.monotonic())
        previous = self.batches.applied_with_hash(file_sha256)
        if previous is not None:
            session.previous_upload = str(previous["finished_at"] or previous["created_at"])
        # One open import per administrator: an older preview of the same admin is closed.
        for other in [s for s in self._sessions.values() if s.user_id == user_id]:
            self._close_session(other.id, "cancelled")
        self._sessions[batch_id] = session
        LOG.info("Import %s analyzed: %s worksheet(s)", batch_id, len(analysis.sheets))
        return session

    def get_session(self, session_id: int, user_id: int, token: str | None = None) -> ImportSession:
        self._expire_old()
        session = self._sessions.get(session_id)
        if session is None or session.user_id != user_id:
            raise ImportError_("import_expired")
        if token is not None and not secrets.compare_digest(session.token, token):
            raise ImportError_("import_expired")
        return session

    def choose_source(self, session: ImportSession, source: str, sheet_index: int | None = None) -> ParseResult:
        """Select the dataset. ``source`` is monthly/general/all/custom or "sheet" (one worksheet)."""
        analysis = session.analysis
        hidden = session.include_hidden
        if source == "sheet" and sheet_index is not None:
            parse = analysis.select([sheet_index], hidden, "sheet")
        elif source == "custom":
            parse = analysis.select(sorted(session.custom), hidden, "custom")
        elif source in ("monthly", "general", "all"):
            parse = analysis.select_source(source, hidden)
        else:
            raise ImportError_("import_expired")
        session.source = source
        session.parse = parse
        self._plans.pop(session.id, None)  # a different dataset invalidates an earlier plan
        session.rotate()
        LOG.info(
            "Import %s source=%s sheets=%s records=%s errors=%s conflicts=%s",
            session.id,
            source,
            len(parse.sheets_used),
            len(parse.records),
            len(parse.errors),
            len(parse.conflicts),
        )
        return parse

    def plan_session(self, session: ImportSession, mode: str) -> ImportPlan:
        if session.parse is None:
            raise ImportError_("import_expired")
        plan = self._make_plan(session.parse, session.user_id, mode, session.id, session.file_sha256)
        session.rotate()
        plan.token = session.token
        self.batches.update_stats(session.id, plan.stats())
        return plan

    def _close_session(self, session_id: int, status: str) -> None:
        self._sessions.pop(session_id, None)
        if self._plans.pop(session_id, None) is not None or status != "applied":
            self.batches.finish(session_id, status)

    # ---- plans -------------------------------------------------------------
    def build_plan(self, parse: ParseResult, user_id: int, file_name: str, mode: str = "merge") -> ImportPlan:
        """Plan for an already selected dataset (no worksheet choice step)."""
        if mode not in IMPORT_MODES:
            raise ValueError(f"unknown import mode {mode!r}")
        batch_id = self.batches.create(user_id, file_name, {"stage": "preview"})
        plan = self._make_plan(parse, user_id, mode, batch_id, "")
        self.batches.update_stats(batch_id, plan.stats())
        return plan

    def _make_plan(self, parse: ParseResult, user_id: int, mode: str, batch_id: int, file_sha256: str) -> ImportPlan:
        if mode not in IMPORT_MODES:
            raise ImportError_("import_expired")
        all_employees = self.employees.all(active=None)
        by_key: dict[str, list[Employee]] = {}
        for emp in all_employees:
            by_key.setdefault(_key(emp), []).append(emp)

        counts = self.employees.counts()
        plan = ImportPlan(
            batch_id=batch_id,
            user_id=user_id,
            created_monotonic=time.monotonic(),
            revision=self.employees.revision(),
            parse=parse,
            mode=mode,
            active_before=counts["active"],
            inactive_before=counts["inactive"],
            file_sha256=file_sha256,
        )
        matched_ids: set[int] = set()
        for rec in parse.records:
            candidates = by_key.get(rec.name_key, [])
            # Prefer an active record when the database holds the same person twice.
            exact = sorted(
                (e for e in candidates if (e.birth_month, e.birth_day) == (rec.month, rec.day)),
                key=lambda e: (not e.is_active, e.id),
            )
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
                change = DateChange(
                    emp.id,
                    emp.full_name,
                    (emp.birth_day, emp.birth_month),
                    (rec.day, rec.month),
                    reactivate=not emp.is_active,
                )
                plan.date_changes.append((change, rec))
            elif len(candidates) > 1:
                plan.ambiguous.append(rec)  # namesakes; HR must resolve manually
                matched_ids.update(e.id for e in candidates)
            else:
                plan.new.append(rec)
        plan.missing = [e for e in all_employees if e.is_active and e.id not in matched_ids]
        self._plans[plan.batch_id] = plan
        self._expire_old()
        return plan

    def get_plan(self, batch_id: int, user_id: int, token: str | None = None) -> ImportPlan:
        self._expire_old()
        plan = self._plans.get(batch_id)
        if plan is None or plan.user_id != user_id:
            raise ImportError_("import_expired")
        if token is not None and not secrets.compare_digest(plan.token, token):
            raise ImportError_("import_expired")
        return plan

    def cancel(self, batch_id: int, user_id: int) -> None:
        owned = self._plans.get(batch_id) or self._sessions.get(batch_id)
        if owned is not None and owned.user_id == user_id:
            self._plans.pop(batch_id, None)
            self._sessions.pop(batch_id, None)
            self.batches.finish(batch_id, "cancelled")
            self.audit.log(user_id, "import_cancel", f"batch:{batch_id}")

    def discard(self, batch_id: int, user_id: int, status: str = "failed") -> None:
        """Close a previewed batch that can no longer be confirmed (e.g. its preview failed)."""
        plan = self._plans.pop(batch_id, None)
        session = self._sessions.pop(batch_id, None)
        if plan is not None or session is not None:
            self.batches.finish(batch_id, status)
            self.audit.log(user_id, f"import_{status}", f"batch:{batch_id}")

    def invalidate_all(self, status: str = "cancelled") -> int:
        """Drop every pending analysis and preview (used by the employee database reset)."""
        ids = set(self._plans) | set(self._sessions)
        self._plans.clear()
        self._sessions.clear()
        for batch_id in ids:
            self.batches.finish(batch_id, status)
        return len(ids)

    def _expire_old(self) -> None:
        now = time.monotonic()
        for batch_id, plan in list(self._plans.items()):
            if now - plan.created_monotonic > PLAN_TTL_SECONDS:
                self._plans.pop(batch_id, None)
                self._sessions.pop(batch_id, None)
                self.batches.finish(batch_id, "expired")
        for batch_id, session in list(self._sessions.items()):
            if now - session.created_monotonic > PLAN_TTL_SECONDS:
                self._sessions.pop(batch_id, None)
                self._plans.pop(batch_id, None)
                self.batches.finish(batch_id, "expired")

    async def apply(self, batch_id: int, user_id: int, token: str | None = None) -> ImportOutcome:
        async with self._lock:
            plan = self.get_plan(batch_id, user_id, token)
            # Single use: whatever happens below, this preview can never be applied twice.
            self._plans.pop(batch_id, None)
            self._sessions.pop(batch_id, None)
            if plan.revision != self.employees.revision():
                self.batches.finish(batch_id, "expired")
                raise ImportError_("import_stale")
            if plan.replace_blocker is not None:
                self.batches.finish(batch_id, "failed")
                raise ImportError_(plan.replace_blocker)
            if plan.change_count == 0:
                self.batches.finish(batch_id, "applied", plan.stats())
                counts = self.employees.counts()
                return ImportOutcome(0, 0, 0, 0, None, counts["active"], counts["inactive"])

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
            except ImportError_:
                self.batches.finish(batch_id, "expired", backup_file=backup_file)
                raise
            except _CountMismatch as exc:
                LOG.error("Import %s rolled back: %s", batch_id, exc)
                self.batches.finish(batch_id, "failed", backup_file=backup_file)
                raise ImportError_("import_count_mismatch") from exc
            except Exception as exc:
                LOG.exception("Import apply failed; transaction rolled back")
                self.batches.finish(batch_id, "failed", backup_file=backup_file)
                raise ImportError_("import_apply_failed") from exc
            LOG.info(
                "Import %s applied: mode=%s source=%s added=%s updated=%s reactivated=%s deactivated=%s active=%s",
                batch_id,
                plan.mode,
                plan.parse.source,
                outcome.added,
                outcome.updated,
                outcome.reactivated,
                outcome.deactivated,
                outcome.active,
            )
            return outcome

    def _apply_locked(self, plan: ImportPlan, user_id: int, backup_file: str | None) -> ImportOutcome:
        added = updated = reactivated = deactivated = 0
        with self.db.transaction():
            # Re-validated inside the write transaction: an edit made while the backup was being
            # written must not be overwritten by an outdated plan.
            if plan.revision != self.employees.revision():
                raise ImportError_("import_stale")
            for rec in plan.new:
                self.employees.add(rec.full_name, rec.greeting_name, rec.month, rec.day, source="import")
                added += 1
            for change, rec in plan.date_changes:
                # Keep the id (and therefore the congratulation history); only the date changes.
                self.employees.update(change.employee_id, month=rec.month, day=rec.day)
                updated += 1
                if change.reactivate:
                    self.employees.set_active(change.employee_id, True)
                    reactivated += 1
            for emp, _rec in plan.reactivate:
                self.employees.set_active(emp.id, True)
                reactivated += 1
            for emp in plan.deactivate:  # replace mode: deactivate, never delete (history is kept)
                self.employees.set_active(emp.id, False)
                deactivated += 1
            counts = self.employees.counts()
            if counts["active"] != plan.expected_active:
                raise _CountMismatch(f"expected {plan.expected_active} active employees, got {counts['active']}")
            stats = plan.stats() | {"deactivated": deactivated, "active_after": counts["active"]}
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
        return ImportOutcome(
            added, updated, reactivated, deactivated, backup_file, counts["active"], counts["inactive"]
        )


def _key(emp: Employee) -> str:
    from ..names import name_key

    return name_key(emp.full_name)
