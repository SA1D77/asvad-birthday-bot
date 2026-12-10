"""Background loop: birthday deliveries, daily backup, unlinked-employee digest, heartbeat."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..clock import Clock, iso
from ..models import Membership
from ..repositories import EmployeeRepo
from .backup import BackupService
from .delivery import DeliveryService, birthdays_today_policy
from .linking import LinkingService
from .notifier import Notifier
from .settings import SettingsService

LOG = logging.getLogger(__name__)
TICK_SECONDS = 30
MAX_ITERATION_SECONDS = 900
MAX_CONSECUTIVE_ERRORS = 5


class Scheduler:
    def __init__(
        self,
        clock: Clock,
        tz: ZoneInfo,
        delivery: DeliveryService,
        backups: BackupService,
        settings: SettingsService,
        employees: EmployeeRepo,
        linking: LinkingService,
        notifier: Notifier,
        heartbeat_path: Path | None,
        interval: float = TICK_SECONDS,
    ) -> None:
        self.clock, self.tz = clock, tz
        self.delivery, self.backups, self.settings = delivery, backups, settings
        self.employees, self.linking, self.notifier = employees, linking, notifier
        self.heartbeat_path = heartbeat_path
        self.interval = interval
        self.consecutive_errors = 0
        self.last_error: str = ""
        self._iteration_started: float | None = None
        self._last_success: float | None = None

    async def run(self, stop: asyncio.Event) -> None:
        heartbeat = asyncio.create_task(self._heartbeat_loop(stop), name="heartbeat")
        try:
            try:
                await self.delivery.recover_after_restart()
            except Exception:
                LOG.exception("Startup recovery failed")
            while not stop.is_set():
                await self.run_once()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.interval)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        LOG.info("Scheduler stopped")

    def healthy(self) -> bool:
        """Alive = an iteration is progressing (e.g. waiting for Gemini) or recently succeeded."""
        now = time.monotonic()
        if self.consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            return False
        if self._iteration_started is not None and now - self._iteration_started < MAX_ITERATION_SECONDS:
            return True
        return self._last_success is not None and now - self._last_success < 3 * self.interval + 60

    async def _heartbeat_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.healthy():
                self.write_heartbeat()
            await asyncio.sleep(min(self.interval, 30))

    async def run_once(self) -> bool:
        self._iteration_started = time.monotonic()
        try:
            await self.delivery.tick()
            await self.daily_backup()
            await self.unlinked_digest()
        except Exception as exc:
            self._iteration_started = None
            self.consecutive_errors += 1
            self.last_error = type(exc).__name__
            LOG.exception("Scheduler iteration failed")
            await self.notifier.notify(
                "scheduler_error",
                "notify_scheduler_error",
                owners_only=True,
                min_interval=3600,
                error=html.escape(type(exc).__name__),
            )
            return False
        self._iteration_started = None
        self._last_success = time.monotonic()
        self.consecutive_errors = 0
        self.write_heartbeat()
        return True

    def write_heartbeat(self) -> None:
        if self.heartbeat_path is None:
            return
        try:
            tmp = self.heartbeat_path.with_suffix(".tmp")
            tmp.write_text(iso(self.clock.now()), encoding="ascii")
            os.replace(tmp, self.heartbeat_path)
        except OSError:
            LOG.warning("Cannot write heartbeat file")

    def _local_now(self) -> datetime:
        return self.clock.now().astimezone(self.tz)

    async def daily_backup(self) -> None:
        now = self._local_now()
        hh, mm = (int(x) for x in self.settings.get("backup_time").split(":"))
        if now.time() < dtime(hh, mm) or self.settings.get("last_auto_backup_date") == now.date().isoformat():
            return
        self.settings.set("last_auto_backup_date", now.date().isoformat())
        try:
            info = await asyncio.to_thread(self.backups.create, "daily")
            removed = await asyncio.to_thread(
                self.backups.apply_retention, self.settings.get_int("backup_retention_days")
            )
        except Exception:
            LOG.exception("Daily backup failed")
            await self.notifier.notify("backup_failed", "notify_backup_failed", owners_only=True, min_interval=3600)
            return
        self.settings.set("last_backup_at", iso(self.clock.now()))
        self.settings.set("last_backup_file", info.name)
        LOG.info("Daily backup done, %s old backups removed", removed)

    async def unlinked_digest(self) -> None:
        """Once a day: warn about upcoming birthdays that cannot be delivered as things stand."""
        days = self.settings.get_int("unlinked_alert_days")
        now = self._local_now()
        if days <= 0 or self.settings.get("last_unlinked_digest_date") == now.date().isoformat():
            return
        start, _ = self.delivery.window(now.date())
        if now < start - timedelta(hours=1):
            return
        self.settings.set("last_unlinked_digest_date", now.date().isoformat())
        policy = self.settings.get("feb29_policy")
        lines: list[str] = []
        for offset in range(1, days + 1):
            day: date = now.date() + timedelta(days=offset)
            for emp in birthdays_today_policy(self.employees, day, policy):
                if not emp.linked:
                    lines.append(f"{day:%d.%m} — {html.escape(emp.full_name)} — ❌ Telegram")
                    continue
                check = await self.linking.refresh_membership(emp.id)
                if check is not None and check.status == Membership.NOT_MEMBER:
                    lines.append(f"{day:%d.%m} — {html.escape(emp.full_name)} — 🚪")
        if lines:
            await self.notifier.notify(
                "unlinked_digest", "notify_unlinked_digest", min_interval=0, days=days, names="\n".join(lines[:40])
            )
