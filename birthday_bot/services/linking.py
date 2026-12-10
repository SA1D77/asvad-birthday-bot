"""Employee <-> Telegram account association.

Identity is established only by:
1. a single-use, expiring registration code that HR hands to the employee
   personally (only a SHA-256 hash of the code is stored), or
2. an administrator linking a numeric Telegram user ID explicitly.

Display names and usernames are never used for matching.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta

from ..clock import Clock, iso, parse_iso
from ..db import Database
from ..models import Membership
from ..repositories import AuditRepo, EmployeeRepo, LinkConflictError, LinkRepo
from .settings import SettingsService
from .telegram_gateway import MembershipCheck, TelegramGateway

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I to avoid confusion
CODE_LEN = 10
MAX_FAILED_ATTEMPTS = 5
FAILED_WINDOW_SECONDS = 3600
_REVOKE_OPEN_CODES = (
    "UPDATE registration_codes SET revoked_at=? WHERE employee_id=? AND used_at IS NULL AND revoked_at IS NULL"
)


class LinkError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RegistrationResult:
    employee_id: int
    full_name: str
    membership: MembershipCheck | None


def normalize_code(raw: str) -> str:
    return "".join(ch for ch in raw.upper() if ch.isalnum())


def format_code(code: str) -> str:
    return f"{code[:5]}-{code[5:]}"


class LinkingService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        employees: EmployeeRepo,
        links: LinkRepo,
        audit: AuditRepo,
        settings: SettingsService,
        gateway: TelegramGateway,
        code_ttl_hours: int,
        pepper: str,
    ) -> None:
        self.db, self.clock = db, clock
        self.employees, self.links, self.audit, self.settings = employees, links, audit, settings
        self.gateway = gateway
        self.ttl = timedelta(hours=code_ttl_hours)
        # Keyed hash: a leaked database alone does not allow brute-forcing codes offline.
        self._pepper = hashlib.sha256(("regcode:" + pepper).encode()).digest()
        self._failures: dict[int, list[float]] = {}

    def _hash(self, code: str) -> str:
        return hmac.new(self._pepper, normalize_code(code).encode(), hashlib.sha256).hexdigest()

    # ---- registration codes ----------------------------------------------
    def create_code(self, employee_id: int, admin_id: int) -> tuple[str, str]:
        """Return (code, expires_at_iso). Previous unused codes of the employee are revoked."""
        emp = self.employees.get(employee_id)
        if emp is None or not emp.is_active:
            raise LinkError("employee_not_found")
        if emp.linked:
            raise LinkError("employee_already_linked")
        code = "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LEN))
        now = self.clock.now()
        expires = now + self.ttl
        with self.db.transaction():
            self.db.execute(
                _REVOKE_OPEN_CODES,
                (iso(now), employee_id),
            )
            self.db.execute(
                """INSERT INTO registration_codes(employee_id, code_hash, created_by, created_at, expires_at)
                   VALUES(?,?,?,?,?)""",
                (employee_id, self._hash(code), admin_id, iso(now), iso(expires)),
            )
            self.audit.log(admin_id, "regcode_create", f"employee:{employee_id}")
        return code, iso(expires)

    def _rate_limited(self, user_id: int) -> bool:
        now = time.monotonic()
        recent = [t for t in self._failures.get(user_id, []) if now - t < FAILED_WINDOW_SECONDS]
        self._failures[user_id] = recent
        return len(recent) >= MAX_FAILED_ATTEMPTS

    def _fail(self, user_id: int, code: str) -> LinkError:
        self._failures.setdefault(user_id, []).append(time.monotonic())
        return LinkError(code)

    async def redeem(self, user_id: int, raw_code: str) -> RegistrationResult:
        if self._rate_limited(user_id):
            raise LinkError("too_many_attempts")
        code = normalize_code(raw_code)
        if len(code) != CODE_LEN or any(ch not in _ALPHABET for ch in code):
            raise self._fail(user_id, "code_invalid")
        if self.links.by_user(user_id) is not None:
            raise LinkError("user_already_linked")
        row = self.db.fetchone("SELECT * FROM registration_codes WHERE code_hash=?", (self._hash(code),))
        if row is None or row["revoked_at"] is not None:
            raise self._fail(user_id, "code_invalid")
        if row["used_at"] is not None:
            raise self._fail(user_id, "code_used")
        expires = parse_iso(row["expires_at"])
        if expires is None or expires <= self.clock.now():
            raise self._fail(user_id, "code_expired")
        employee_id = int(row["employee_id"])
        emp = self.employees.get(employee_id)
        if emp is None or not emp.is_active:
            raise self._fail(user_id, "code_invalid")
        with self.db.transaction():
            # Compare-and-set: a code can be consumed exactly once even under races.
            cur = self.db.execute(
                "UPDATE registration_codes SET used_at=?, used_by=? "
                "WHERE id=? AND used_at IS NULL AND revoked_at IS NULL",
                (iso(self.clock.now()), user_id, row["id"]),
            )
            if cur.rowcount != 1:
                raise LinkError("code_used")
            try:
                self.links.link(employee_id, user_id, "code", None)
            except LinkConflictError as exc:
                raise LinkError(str(exc)) from exc
            self.audit.log(user_id, "link_self", f"employee:{employee_id}")
        self._failures.pop(user_id, None)
        check = await self.refresh_membership(employee_id)
        return RegistrationResult(employee_id, emp.full_name, check)

    # ---- admin operations -------------------------------------------------
    async def admin_link(self, employee_id: int, telegram_user_id: int, admin_id: int) -> MembershipCheck | None:
        if telegram_user_id <= 0:
            raise LinkError("bad_user_id")
        emp = self.employees.get(employee_id)
        if emp is None:
            raise LinkError("employee_not_found")
        with self.db.transaction():
            try:
                self.links.link(employee_id, telegram_user_id, "admin", admin_id)
            except LinkConflictError as exc:
                raise LinkError(str(exc)) from exc
            self.db.execute(
                _REVOKE_OPEN_CODES,
                (iso(self.clock.now()), employee_id),
            )
            self.audit.log(admin_id, "link_admin", f"employee:{employee_id}")
        return await self.refresh_membership(employee_id)

    def unlink(self, employee_id: int, admin_id: int) -> bool:
        with self.db.transaction():
            removed = self.links.unlink(employee_id)
            if removed:
                self.audit.log(admin_id, "unlink", f"employee:{employee_id}")
        return removed

    async def refresh_membership(self, employee_id: int) -> MembershipCheck | None:
        """Ask Telegram; only definite answers are persisted."""
        chat_id = self.settings.group_chat_id
        link = self.links.by_employee(employee_id)
        if chat_id is None or link is None:
            return None
        check = await self.gateway.membership(chat_id, int(link["telegram_user_id"]))
        if check.status != Membership.UNKNOWN:
            self.links.set_membership(employee_id, check.status)
        return check

    def on_member_event(self, telegram_user_id: int, is_member: bool) -> int | None:
        """Called from chat_member / service-message updates for the configured group."""
        return self.links.set_membership_by_user(
            telegram_user_id, Membership.MEMBER if is_member else Membership.NOT_MEMBER
        )
