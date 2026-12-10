"""Centralized, validated configuration loaded from environment variables.

Only secrets and deployment-level values live here. Operational settings that
HR administrators change at runtime (send time, language, approval mode...) are
stored in the database (see ``services/settings.py``) and only take their
*initial* defaults from the environment.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_TOKEN_RE = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{30,}$")


class ConfigError(ValueError):
    """Raised when the environment configuration is invalid."""


@dataclass(frozen=True)
class Config:
    bot_token: str = field(repr=False)
    owner_ids: frozenset[int]
    gemini_api_key: str = field(default="", repr=False)
    gemini_model: str = "gemini-3.8-flash"
    gemini_timeout_seconds: float = 20.0
    gemini_max_retries: int = 3
    company_name: str = "ASVAD Logistics"
    timezone_name: str = "Asia/Tashkent"
    default_send_time: str = "09:00"
    default_language: str = "ru"
    db_path: Path = Path("/data/birthday.sqlite3")
    backup_dir: Path = Path("/backups")
    heartbeat_path: Path = Path("/data/heartbeat")
    lock_path: Path = Path("/data/bot.lock")
    tmp_dir: Path = Path("/data/tmp")
    max_upload_mb: int = 5
    registration_code_ttl_hours: int = 72
    log_level: str = "INFO"
    log_format: str = "json"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def gemini_enabled(self) -> bool:
        return bool(self.gemini_api_key)


def _int(env: dict[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if not lo <= value <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return value


def parse_owner_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for raw_part in raw.replace(";", ",").split(","):
        part = raw_part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) <= 0:
            raise ConfigError("OWNER_IDS must contain positive numeric Telegram user IDs")
        ids.add(int(part))
    return frozenset(ids)


def load_config(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    token = env.get("BOT_TOKEN", "").strip()
    if not token:
        raise ConfigError("BOT_TOKEN is required")
    if not _TOKEN_RE.match(token):
        raise ConfigError("BOT_TOKEN has an invalid format")
    owners = parse_owner_ids(env.get("OWNER_IDS", ""))
    if not owners:
        raise ConfigError("OWNER_IDS must contain at least one Telegram user ID")

    tz_name = env.get("BOT_TIMEZONE", "").strip() or "Asia/Tashkent"
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"Unknown BOT_TIMEZONE: {tz_name}") from exc

    send_time = env.get("DEFAULT_SEND_TIME", "").strip() or "09:00"
    if not _TIME_RE.match(send_time):
        raise ConfigError("DEFAULT_SEND_TIME must be HH:MM")

    language = env.get("DEFAULT_LANGUAGE", "").strip() or "ru"
    if language not in ("ru", "uz", "ru_uz"):
        raise ConfigError("DEFAULT_LANGUAGE must be ru, uz or ru_uz")

    model = env.get("GEMINI_MODEL", "").strip() or "gemini-3.8-flash"
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,80}", model):
        raise ConfigError("GEMINI_MODEL has an invalid format")

    company = " ".join(env.get("COMPANY_NAME", "").split()) or "ASVAD Logistics"
    if len(company) > 80:
        raise ConfigError("COMPANY_NAME is too long")

    data_dir = Path(env.get("DATA_DIR", "").strip() or "/data")
    db_path = Path(env.get("DB_PATH", "").strip() or str(data_dir / "birthday.sqlite3"))
    log_format = env.get("LOG_FORMAT", "").strip().lower() or "json"
    if log_format not in ("json", "text"):
        raise ConfigError("LOG_FORMAT must be json or text")
    log_level = env.get("LOG_LEVEL", "").strip().upper() or "INFO"
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")

    timeout = _int(env, "GEMINI_TIMEOUT_SECONDS", 20, 3, 120)
    return Config(
        bot_token=token,
        owner_ids=owners,
        gemini_api_key=env.get("GEMINI_API_KEY", "").strip(),
        gemini_model=model,
        gemini_timeout_seconds=float(timeout),
        gemini_max_retries=_int(env, "GEMINI_MAX_RETRIES", 3, 0, 6),
        company_name=company,
        timezone_name=tz_name,
        default_send_time=send_time,
        default_language=language,
        db_path=db_path,
        backup_dir=Path(env.get("BACKUP_DIR", "").strip() or "/backups"),
        heartbeat_path=Path(env.get("HEARTBEAT_PATH", "").strip() or str(data_dir / "heartbeat")),
        lock_path=data_dir / "bot.lock",
        tmp_dir=data_dir / "tmp",
        max_upload_mb=_int(env, "MAX_UPLOAD_MB", 5, 1, 20),
        registration_code_ttl_hours=_int(env, "REGISTRATION_CODE_TTL_HOURS", 72, 1, 720),
        log_level=log_level,
        log_format=log_format,
    )
