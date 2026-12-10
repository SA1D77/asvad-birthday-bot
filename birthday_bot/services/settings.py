"""Runtime (database-stored) settings with validation and typed accessors."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from ..clock import Clock, iso
from ..config import Config
from ..db import Database

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _time(v: str) -> bool:
    return bool(_TIME_RE.match(v))


def _bool(v: str) -> bool:
    return v in ("0", "1")


def _int_range(lo: int, hi: int) -> Callable[[str], bool]:
    def check(v: str) -> bool:
        return v.lstrip("-").isdigit() and lo <= int(v) <= hi

    return check


def _text(max_len: int) -> Callable[[str], bool]:
    return lambda v: len(v) <= max_len


@dataclass(frozen=True)
class SettingSpec:
    default: str
    validate: Callable[[str], bool]
    owner_only: bool = False


class SettingsService:
    def __init__(self, db: Database, clock: Clock, config: Config) -> None:
        self.db, self.clock = db, clock
        self.specs: dict[str, SettingSpec] = {
            "auto_enabled": SettingSpec("0", _bool),
            "send_time": SettingSpec(config.default_send_time, _time),
            "message_language": SettingSpec(config.default_language, lambda v: v in ("ru", "uz", "ru_uz")),
            "approval_mode": SettingSpec("0", _bool),
            "feb29_policy": SettingSpec("feb28", lambda v: v in ("feb28", "mar1", "skip")),
            "recovery_window_hours": SettingSpec("8", _int_range(1, 14)),
            "signature_ru": SettingSpec("", _text(300)),
            "signature_uz": SettingSpec("", _text(300)),
            "images_enabled": SettingSpec("0", _bool),
            "unlinked_alert_days": SettingSpec("7", _int_range(0, 30)),
            "backup_time": SettingSpec("03:00", _time, owner_only=True),
            "backup_retention_days": SettingSpec("30", _int_range(3, 365), owner_only=True),
            "group_chat_id": SettingSpec("", lambda v: v == "" or v.lstrip("-").isdigit(), owner_only=True),
            "group_title": SettingSpec("", _text(255), owner_only=True),
            # Internal bookkeeping (not editable from the UI)
            "last_scheduler_run": SettingSpec("", _text(64)),
            "last_scheduler_success": SettingSpec("", _text(64)),
            "last_backup_at": SettingSpec("", _text(64)),
            "last_backup_file": SettingSpec("", _text(255)),
            "last_auto_backup_date": SettingSpec("", _text(16)),
            "last_unlinked_digest_date": SettingSpec("", _text(16)),
            "last_processed_date": SettingSpec("", _text(16)),
            "fallback_recent": SettingSpec("[]", _text(2000)),
        }

    def get(self, key: str) -> str:
        spec = self.specs[key]
        value = self.db.scalar("SELECT value FROM settings WHERE key=?", (key,))
        if value is None or not spec.validate(str(value)):
            return spec.default
        return str(value)

    def set(self, key: str, value: str, actor: int | None = None) -> None:
        spec = self.specs[key]
        if not spec.validate(value):
            raise ValueError(f"invalid value for {key}")
        self.db.execute(
            """INSERT INTO settings(key, value, updated_at, updated_by) VALUES(?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at,
               updated_by=excluded.updated_by""",
            (key, value, iso(self.clock.now()), actor),
        )

    def get_bool(self, key: str) -> bool:
        return self.get(key) == "1"

    def get_int(self, key: str) -> int:
        return int(self.get(key))

    @property
    def group_chat_id(self) -> int | None:
        value = self.get("group_chat_id")
        return int(value) if value else None
