"""Plain data objects shared across layers."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    NONE = "none"
    EMPLOYEE = "employee"
    ADMIN = "admin"
    OWNER = "owner"

    @property
    def is_admin(self) -> bool:
        return self in (Role.ADMIN, Role.OWNER)


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    DEFERRED = "deferred"
    SENDING = "sending"
    SENT = "sent"
    UNCERTAIN = "uncertain"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


# States that the scheduler may still act on for the occasion day.
OPEN_STATUSES = (
    DeliveryStatus.PENDING,
    DeliveryStatus.AWAITING_APPROVAL,
    DeliveryStatus.APPROVED,
    DeliveryStatus.DEFERRED,
)
# States in which the message text may still be edited/regenerated.
EDITABLE_STATUSES = OPEN_STATUSES
FINAL_STATUSES = (
    DeliveryStatus.SENT,
    DeliveryStatus.FAILED,
    DeliveryStatus.SKIPPED,
    DeliveryStatus.CANCELLED,
)


class Membership(StrEnum):
    MEMBER = "member"
    NOT_MEMBER = "not_member"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Employee:
    id: int
    full_name: str
    greeting_name: str
    birth_month: int
    birth_day: int
    is_active: bool
    source: str
    telegram_user_id: int | None = None
    membership_status: str | None = None
    membership_checked_at: str | None = None

    @property
    def linked(self) -> bool:
        return self.telegram_user_id is not None

    @property
    def birthday_label(self) -> str:
        return f"{self.birth_day:02d}.{self.birth_month:02d}"

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Employee:
        keys = row.keys()
        return cls(
            id=row["id"],
            full_name=row["full_name"],
            greeting_name=row["greeting_name"],
            birth_month=row["birth_month"],
            birth_day=row["birth_day"],
            is_active=bool(row["is_active"]),
            source=row["source"],
            telegram_user_id=row["telegram_user_id"] if "telegram_user_id" in keys else None,
            membership_status=row["membership_status"] if "membership_status" in keys else None,
            membership_checked_at=row["membership_checked_at"] if "membership_checked_at" in keys else None,
        )


@dataclass(frozen=True)
class Delivery:
    id: int
    employee_id: int
    occasion_date: str
    year: int
    status: DeliveryStatus
    status_reason: str | None
    message_text: str | None
    message_language: str | None
    text_source: str | None
    attempts: int
    next_attempt_at: str | None
    approval_requested_at: str | None
    approved_by: int | None
    notified_reason: str | None
    telegram_message_id: int | None
    updated_at: str
    sent_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Delivery:
        return cls(
            id=row["id"],
            employee_id=row["employee_id"],
            occasion_date=row["occasion_date"],
            year=row["year"],
            status=DeliveryStatus(row["status"]),
            status_reason=row["status_reason"],
            message_text=row["message_text"],
            message_language=row["message_language"],
            text_source=row["text_source"],
            attempts=row["attempts"],
            next_attempt_at=row["next_attempt_at"],
            approval_requested_at=row["approval_requested_at"],
            approved_by=row["approved_by"],
            notified_reason=row["notified_reason"],
            telegram_message_id=row["telegram_message_id"],
            updated_at=row["updated_at"],
            sent_at=row["sent_at"],
        )
