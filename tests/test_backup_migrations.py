import sqlite3
from datetime import timedelta

import pytest

from birthday_bot.db import Database
from birthday_bot.migrations import MIGRATIONS, Migration, current_version, migrate
from birthday_bot.services.backup import BackupError, verify_backup_file
from tests.conftest import OWNER_ID, add_employee


def test_backup_create_verify_and_restore(ctx, clock):
    add_employee(ctx, "До Бэкапа", 1, 1)
    info = ctx.backups.create("manual")
    assert verify_backup_file(info.path)
    assert ctx.backups.checksum_ok(info)
    add_employee(ctx, "После Бэкапа", 2, 2)
    clock.set(clock.now() + timedelta(seconds=5))
    ctx.backups.restore(info.name)
    assert [e.full_name for e in ctx.employees.all()] == ["До Бэкапа"]
    reasons = {b.reason for b in ctx.backups.list()}
    assert "pre_restore" in reasons  # safety copy of the replaced state


def test_corrupted_backup_is_rejected(ctx):
    info = ctx.backups.create("manual")
    data = bytearray(info.path.read_bytes())
    for i in range(0, len(data), 7):  # flip bytes across every page
        data[i] ^= 0xFF
    info.path.write_bytes(bytes(data))
    assert not ctx.backups.checksum_ok(info)
    with pytest.raises(BackupError):
        ctx.backups.restore(info.name)


def test_backup_name_traversal_rejected(ctx):
    with pytest.raises(BackupError):
        ctx.backups.get("../birthday.sqlite3")


def test_retention_never_deletes_last_valid_backups(ctx, clock):
    for _ in range(5):
        ctx.backups.create("daily")
        clock.set(clock.now() + timedelta(days=10))
    removed = ctx.backups.apply_retention(days=3)
    assert removed == 2
    assert len(ctx.backups.list()) == 3


def test_retention_keeps_everything_if_nothing_verifies(ctx, clock):
    info = ctx.backups.create("daily")
    info.path.write_bytes(b"garbage")
    clock.set(clock.now() + timedelta(days=100))
    assert ctx.backups.apply_retention(days=3) == 0
    assert info.path.exists()


async def test_daily_backup_runs_once_per_day(ctx, clock):
    from tests.conftest import local

    clock.set(local(2026, 12, 10, 3, 1))
    await ctx.scheduler.daily_backup()
    await ctx.scheduler.daily_backup()
    assert len(ctx.backups.list()) == 1
    assert ctx.settings.get("last_backup_at")


def test_fresh_migration_and_idempotency(tmp_path):
    db = Database(tmp_path / "x.sqlite3")
    db.open()
    assert migrate(db) == [m.version for m in MIGRATIONS]
    assert migrate(db) == []
    assert current_version(db) == MIGRATIONS[-1].version
    fk = db.scalar("PRAGMA foreign_keys")
    assert fk == 1
    assert db.scalar("PRAGMA journal_mode") == "wal"
    db.close()


def test_failed_migration_rolls_back(tmp_path):
    db = Database(tmp_path / "x.sqlite3")
    db.open()
    migrate(db)

    def broken(conn):
        conn.execute("CREATE TABLE half_done(x INTEGER)")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        migrate(db, [*MIGRATIONS, Migration(99, "broken", broken)])
    assert current_version(db) == MIGRATIONS[-1].version
    assert db.scalar("SELECT name FROM sqlite_master WHERE name='half_done'") is None
    db.close()


def test_backup_hook_called_before_migration(tmp_path):
    db = Database(tmp_path / "x.sqlite3")
    db.open()
    calls = []
    migrate(db, before=lambda pending: calls.append([m.version for m in pending]))
    assert calls == [[1]]
    db.close()


def _make_legacy_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """CREATE TABLE employees(id TEXT PRIMARY KEY, name TEXT NOT NULL, month INTEGER NOT NULL, day INTEGER NOT NULL,
               dept TEXT, role TEXT);
           CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
           CREATE TABLE deliveries(employee_id TEXT, year INTEGER, status TEXT, updated TEXT, PRIMARY KEY(employee_id,year));
           INSERT INTO employees VALUES('h1','TEST NAME',12,10,'','Менеджер');
           INSERT INTO employees VALUES('h2','Другой Сотрудник',1,1,'','');
           INSERT INTO settings VALUES('group','-100555'),('enabled','1'),('time','10:30'),('lang','uz'),('offset','42');
           INSERT INTO deliveries VALUES('h1',2026,'sent','2026-12-10T09:00:00+05:00');"""
    )
    conn.commit()
    conn.close()


async def test_legacy_v1_database_is_converted(tmp_path, config, gateway, clock):
    from birthday_bot.context import build_context
    from birthday_bot.services.gemini import GeminiClient
    from tests.conftest import local

    path = tmp_path / "legacy.sqlite3"
    _make_legacy_db(path)
    db = Database(path)
    db.open()
    migrate(db)
    ctx = build_context(config, db, gateway, clock=clock, gemini=GeminiClient("", "m", 5, 0))
    ctx.delivery.pause = 0
    names = sorted(e.full_name for e in ctx.employees.all())
    assert names == sorted(["Другой Сотрудник", "Test Name"])
    assert ctx.settings.group_chat_id == -100555
    assert ctx.settings.get("send_time") == "10:30"
    assert ctx.settings.get("message_language") == "uz"
    assert ctx.settings.get_bool("auto_enabled")
    assert db.scalar("SELECT name FROM sqlite_master WHERE name LIKE 'legacy_%'") is None
    # the employee already congratulated by v1 this year must not be congratulated again
    emp = ctx.employees.find_by_name_key("test name")[0]
    ctx.links.link(emp.id, 500, "admin", OWNER_ID)
    clock.set(local(2026, 12, 10, 11, 0))
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    db.close()


def test_backups_are_self_contained_files_and_restore_keeps_wal(ctx, clock):
    add_employee(ctx, "Файловый Тест", 1, 1)
    info = ctx.backups.create("manual")
    assert verify_backup_file(info.path)
    clock.set(clock.now() + timedelta(seconds=5))
    ctx.backups.restore(info.name)
    leftovers = sorted(p.name for p in info.path.parent.iterdir() if p.suffix not in {".sqlite3", ".sha256"})
    assert leftovers == []
    assert ctx.db.scalar("PRAGMA journal_mode") == "wal"
    assert [e.full_name for e in ctx.employees.all()] == ["Файловый Тест"]
