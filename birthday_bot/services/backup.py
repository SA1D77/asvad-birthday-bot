"""Database backups: creation (SQLite online backup API), verification, retention, restore.

Backups contain personal data: files are created with mode 0600 inside a
0700 directory, and are only ever offered to owners.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..clock import Clock
from ..db import Database, restrict_permissions

LOG = logging.getLogger(__name__)
_NAME_RE = re.compile(r"^birthday-(\d{8}-\d{6})-([a-z_]{1,20})(?:-(\d{1,3}))?\.sqlite3$")
MIN_KEEP = 3


class BackupError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    created: datetime
    reason: str
    size: int

    @property
    def name(self) -> str:
        return self.path.name


def verify_backup_file(path: Path) -> bool:
    """Open read-only and run a full integrity check plus a schema sanity check."""
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or row[0] != "ok":
            return False
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {"employees", "schema_migrations", "deliveries"} <= tables
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


class BackupService:
    def __init__(self, db: Database, backup_dir: Path, clock: Clock, tz_name: str) -> None:
        self.db = db
        self.dir = backup_dir
        self.clock = clock
        self.tz_name = tz_name

    def _ensure_dir(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            with contextlib.suppress(PermissionError):
                os.chmod(self.dir, 0o700)

    def create(self, reason: str) -> BackupInfo:
        """Create and verify a backup. Safe to call while the bot is running (WAL)."""
        if not re.fullmatch(r"[a-z_]{1,20}", reason):
            raise ValueError("bad backup reason")
        if self.db.path == ":memory:":
            raise BackupError("backup_memory_db")
        self._ensure_dir()
        stamp = self.clock.now().strftime("%Y%m%d-%H%M%S")
        target = self.dir / f"birthday-{stamp}-{reason}.sqlite3"
        counter = 1
        while target.exists():
            counter += 1
            target = self.dir / f"birthday-{stamp}-{reason}-{counter}.sqlite3"
        tmp = target.with_suffix(".partial")
        old_umask = os.umask(0o077) if os.name == "posix" else None
        try:
            src = sqlite3.connect(f"file:{Path(self.db.path).as_posix()}?mode=ro", uri=True)
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
                # The copy inherits WAL mode from the live DB; make it a self-contained single file
                # so opening it later (verify/restore) leaves no -wal/-shm files behind.
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
                src.close()
            for leftover in (Path(f"{tmp}-wal"), Path(f"{tmp}-shm")):
                leftover.unlink(missing_ok=True)
            restrict_permissions(tmp)
            if not verify_backup_file(tmp):
                tmp.unlink(missing_ok=True)
                raise BackupError("backup_verify_failed")
            os.replace(tmp, target)
            target.with_suffix(".sha256").write_text(_sha256(target) + "\n", encoding="ascii")
            restrict_permissions(target.with_suffix(".sha256"))
        except sqlite3.Error as exc:
            tmp.unlink(missing_ok=True)
            raise BackupError("backup_failed") from exc
        finally:
            if old_umask is not None:
                os.umask(old_umask)
        info = self._info(target)
        assert info is not None
        LOG.info("Backup created: %s", target.name)
        return info

    def _info(self, path: Path) -> BackupInfo | None:
        m = _NAME_RE.match(path.name)
        if not m:
            return None
        created = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=self.clock.now().tzinfo)
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return None
        return BackupInfo(path=path, created=created, reason=m.group(2), size=size)

    def list(self) -> list[BackupInfo]:
        if not self.dir.exists():
            return []
        infos = [i for p in self.dir.glob("birthday-*.sqlite3") if (i := self._info(p)) is not None]
        return sorted(infos, key=lambda i: i.created, reverse=True)

    def get(self, name: str) -> BackupInfo:
        if "/" in name or "\\" in name or not name.startswith("birthday-"):
            raise BackupError("backup_not_found")
        path = self.dir / name
        info = self._info(path) if path.is_file() else None
        if info is None:
            raise BackupError("backup_not_found")
        return info

    def checksum_ok(self, info: BackupInfo) -> bool:
        sidecar = info.path.with_suffix(".sha256")
        if not sidecar.exists():
            return verify_backup_file(info.path)
        return sidecar.read_text(encoding="ascii").strip() == _sha256(info.path) and verify_backup_file(info.path)

    def apply_retention(self, days: int) -> int:
        """Delete backups older than ``days`` but always keep the newest MIN_KEEP verified ones."""
        backups = self.list()
        cutoff = self.clock.now() - timedelta(days=days)
        protected: list[BackupInfo] = []
        for info in backups:  # newest first
            if len(protected) >= MIN_KEEP:
                break
            if verify_backup_file(info.path):
                protected.append(info)
        if not protected:
            return 0  # never delete anything if no verified backup exists
        removed = 0
        keep = {p.path for p in protected}
        for info in backups:
            if info.path in keep or info.created >= cutoff:
                continue
            info.path.unlink(missing_ok=True)
            info.path.with_suffix(".sha256").unlink(missing_ok=True)
            removed += 1
        return removed

    def restore(self, name: str) -> BackupInfo:
        """Replace the live database contents with a verified backup.

        A safety backup of the current state is taken first. The copy uses the
        SQLite backup API into the live connection, so the swap is atomic from
        SQLite's point of view.
        """
        info = self.get(name)
        if not self.checksum_ok(info):
            raise BackupError("backup_verify_failed")
        self.create("pre_restore")
        src = sqlite3.connect(f"file:{info.path.as_posix()}?mode=ro", uri=True)
        try:
            src.backup(self.db.conn)
        except sqlite3.Error as exc:
            raise BackupError("restore_failed") from exc
        finally:
            src.close()
        self.db.conn.execute("PRAGMA journal_mode=WAL")  # the restored pages carry the backup's journal mode
        if not self.db.integrity_ok():
            raise BackupError("restore_failed")
        LOG.warning("Database restored from backup %s", info.name)
        return info
