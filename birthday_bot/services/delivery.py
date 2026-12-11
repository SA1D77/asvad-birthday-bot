"""Birthday delivery outbox and state machine.

One row per (employee, year) in ``deliveries`` - the unique constraint is the
primary duplicate guard. State changes are compare-and-set updates, so two
concurrent workers can never both claim the same row for sending.

    pending ──► awaiting_approval ──(admin)──► approved
       │                                         │
       ├──► deferred (group not configured / unreachable / API unavailable) ◄──┤
       │        │ (re-checked with backoff until the window closes)         │
       ▼        ▼                                                  ▼
    sending ──► sent                     (window closed) ──► skipped
       │
       ├──► uncertain  (timeout after request: maybe delivered; NEVER auto-retried)
       └──► failed     (Telegram definitively refused)

Telegram offers no idempotency keys, so delivery is *at most once* by
construction: an ambiguous outcome is surfaced to administrators instead of
being retried, and a crash while ``sending`` turns into ``uncertain``.

Since v2.1.0 every active employee from the HR spreadsheet is eligible: the bot does not know
employees' Telegram accounts, never checks group membership and never mentions anyone - the
name is plain, HTML-escaped text.
"""

from __future__ import annotations

import asyncio
import calendar
import html
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..clock import Clock, iso, parse_iso
from ..db import Database
from ..models import OPEN_STATUSES, Delivery, DeliveryStatus, Employee
from ..repositories import AuditRepo, DeliveryRepo, EmployeeRepo, ImageRepo
from .greetings import GreetingComposer
from .notifier import Notifier
from .settings import SettingsService
from .telegram_gateway import (
    AmbiguousDeliveryError,
    ChatMigratedError,
    NotDeliveredError,
    TelegramGateway,
)

LOG = logging.getLogger(__name__)
S = DeliveryStatus
OPEN = tuple(s.value for s in OPEN_STATUSES)
SENDABLE_FROM = (S.PENDING.value, S.APPROVED.value, S.DEFERRED.value, S.AWAITING_APPROVAL.value)
# Problems with the corporate group itself, not with one employee: one alert per day, not per person.
GROUP_REASONS = frozenset({"group_not_configured", "group_unreachable"})
# Telegram refused a group post because of the group setup. The message was certainly NOT
# published, so it is safe to retry within the day's window once an admin fixes the group.
GROUP_SEND_FAILURES = frozenset({"chat_not_found", "forbidden", "no_rights"})
GROUP_ALERT_INTERVAL = 86400
CAPTION_LIMIT = 1024
PAUSE_BETWEEN_MESSAGES = 1.5  # seconds; keeps well below Telegram group limits


def backoff_minutes(reason: str, attempts: int) -> int:
    if reason in GROUP_REASONS:
        return 30
    return int(min(30, 2 * (2 ** min(attempts, 4))))


def birthdays_today_policy(employees: EmployeeRepo, day: date, policy: str) -> list[Employee]:
    """Active employees celebrating on ``day`` with the configured 29 February policy."""
    people = list(employees.birthdays_on(day.month, day.day))
    if not calendar.isleap(day.year) and (
        (policy == "feb28" and (day.month, day.day) == (2, 28)) or (policy == "mar1" and (day.month, day.day) == (3, 1))
    ):
        people += employees.birthdays_on(2, 29)
    return people


def occasion_date_for(emp: Employee, year: int, policy: str) -> date | None:
    if (emp.birth_month, emp.birth_day) == (2, 29) and not calendar.isleap(year):
        if policy == "feb28":
            return date(year, 2, 28)
        if policy == "mar1":
            return date(year, 3, 1)
        return None
    return date(year, emp.birth_month, emp.birth_day)


@dataclass(frozen=True)
class ProcessResult:
    outcome: str  # sent | deferred | awaiting_approval | uncertain | failed | skipped | busy | cancelled | noop
    reason: str = ""


class DeliveryService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        tz: ZoneInfo,
        settings: SettingsService,
        employees: EmployeeRepo,
        deliveries: DeliveryRepo,
        images: ImageRepo,
        audit: AuditRepo,
        composer: GreetingComposer,
        gateway: TelegramGateway,
        notifier: Notifier,
        *,
        pause: float = PAUSE_BETWEEN_MESSAGES,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.db, self.clock, self.tz = db, clock, tz
        self.settings, self.employees, self.deliveries = settings, employees, deliveries
        self.images, self.audit, self.composer = images, audit, composer
        self.gateway, self.notifier = gateway, notifier
        self.lock = asyncio.Lock()
        self.pause = pause
        self._sleep = sleep
        self.approval_markup: Callable[[int, str], Any] | None = None  # set by the bot layer
        self.rng = random.Random()

    # ---- time helpers ----------------------------------------------------
    def now_local(self) -> datetime:
        return self.clock.now().astimezone(self.tz)

    def window(self, day: date) -> tuple[datetime, datetime]:
        hh, mm = (int(x) for x in self.settings.get("send_time").split(":"))
        start = datetime.combine(day, time(hh, mm), tzinfo=self.tz)
        end_of_day = datetime.combine(day, time(23, 59, 59), tzinfo=self.tz)
        end = min(start + timedelta(hours=self.settings.get_int("recovery_window_hours")), end_of_day)
        return start, end

    def next_run(self) -> datetime | None:
        if not self.settings.get_bool("auto_enabled"):
            return None
        now = self.now_local()
        start, _ = self.window(now.date())
        return start if now < start else self.window(now.date() + timedelta(days=1))[0]

    # ---- startup recovery ------------------------------------------------
    async def recover_after_restart(self) -> None:
        """Called once at startup, before the scheduler loop starts."""
        today = self.now_local().date().isoformat()
        interrupted = self.deliveries.with_status((S.SENDING.value,))
        for d in interrupted:
            self.deliveries.transition(
                d.id, from_statuses=(S.SENDING.value,), to=S.UNCERTAIN, status_reason="interrupted"
            )
        if interrupted:
            await self.notifier.notify("interrupted", "notify_interrupted", min_interval=0, count=len(interrupted))
        stale = [d for d in self.deliveries.with_status(OPEN) if d.occasion_date < today]
        for d in stale:
            self.deliveries.transition(
                d.id, from_statuses=OPEN, to=S.SKIPPED, status_reason=d.status_reason or "missed"
            )
        await self._report_missed_days()

    async def _report_missed_days(self) -> None:
        """Birthdays on days the bot was completely offline are reported, never sent late."""
        last = self.settings.get("last_processed_date")
        if not last or not self.settings.get_bool("auto_enabled"):
            return
        today = self.now_local().date()
        try:
            day = date.fromisoformat(last) + timedelta(days=1)
        except ValueError:
            return
        names: list[str] = []
        policy = self.settings.get("feb29_policy")
        guard = 0
        while day < today and guard < 31:
            for emp in birthdays_today_policy(self.employees, day, policy):
                if self.deliveries.for_employee_year(emp.id, day.year) is None:
                    names.append(f"{day:%d.%m} — {html.escape(emp.full_name)}")
            day += timedelta(days=1)
            guard += 1
        if names:
            await self.notifier.notify("missed_days", "notify_missed_days", min_interval=0, names="\n".join(names[:30]))

    # ---- main tick -------------------------------------------------------
    async def tick(self) -> None:
        async with self.lock:
            now = self.now_local()
            today = now.date()
            self.settings.set("last_scheduler_run", iso(self.clock.now()))
            await self._close_past_days(today)
            if not self.settings.get_bool("auto_enabled"):
                return
            start, end = self.window(today)
            if now < start:
                return
            if now > end:
                await self._close_day(today, "window_expired")
                self.settings.set("last_processed_date", today.isoformat())
                return
            for emp in birthdays_today_policy(self.employees, today, self.settings.get("feb29_policy")):
                self.deliveries.ensure(emp.id, today.isoformat())
            actionable = {S.PENDING, S.APPROVED, S.DEFERRED}
            if not self.settings.get_bool("approval_mode"):
                actionable.add(S.AWAITING_APPROVAL)  # approval mode was switched off meanwhile
            for d in self.deliveries.on_date(today.isoformat()):
                if d.status not in actionable:
                    continue
                due_at = parse_iso(d.next_attempt_at)
                if due_at is not None and due_at > self.clock.now():
                    continue
                await self._process(d)
            self.settings.set("last_processed_date", today.isoformat())
            self.settings.set("last_scheduler_success", iso(self.clock.now()))

    async def _close_past_days(self, today: date) -> None:
        stale = [d for d in self.deliveries.with_status(OPEN) if d.occasion_date < today.isoformat()]
        for d in stale:
            self.deliveries.transition(
                d.id, from_statuses=OPEN, to=S.SKIPPED, status_reason=d.status_reason or "window_expired"
            )

    async def _close_day(self, day: date, reason: str) -> None:
        names = []
        for d in self.deliveries.on_date(day.isoformat()):
            if d.status.value in OPEN and self.deliveries.transition(
                d.id, from_statuses=OPEN, to=S.SKIPPED, status_reason=d.status_reason or reason
            ):
                emp = self.employees.get(d.employee_id)
                names.append(f"{html.escape(emp.full_name if emp else '?')} — {d.status_reason or reason}")
        if names:
            await self.notifier.notify(
                f"closed:{day}", "notify_day_closed", min_interval=0, names="\n".join(names[:30])
            )

    # ---- single delivery ---------------------------------------------------
    async def ensure_text(self, d: Delivery, emp: Employee, *, force: bool = False) -> Delivery:
        if d.message_text and not force:
            return d
        mode = self.settings.get("message_language")
        composed = await self.composer.compose(emp.greeting_name, mode, self.deliveries.recent_texts())
        self.deliveries.transition(
            d.id,
            from_statuses=(d.status.value,),
            to=d.status,
            message_text=composed.html,
            message_language=composed.language,
            text_source=composed.source,
            approved_by=None if force else d.approved_by,
        )
        refreshed = self.deliveries.get(d.id)
        assert refreshed is not None
        return refreshed

    def prepare(self, employee_id: int, occasion: date) -> Delivery:
        return self.deliveries.ensure(employee_id, occasion.isoformat())

    async def _defer(self, d: Delivery, reason: str, notify_key: str | None = None, **params: Any) -> ProcessResult:
        minutes = backoff_minutes(reason, d.attempts)
        next_at = self.clock.now() + timedelta(minutes=minutes)
        self.deliveries.transition(
            d.id,
            from_statuses=SENDABLE_FROM,
            to=S.DEFERRED,
            status_reason=reason,
            next_attempt_at=iso(next_at),
            attempts=d.attempts + 1,
        )
        if notify_key and d.notified_reason != reason:
            self.deliveries.update_fields(d.id, notified_reason=reason)
            if reason in GROUP_REASONS:
                await self.notifier.notify(
                    f"group:{reason}:{d.occasion_date}", notify_key, min_interval=GROUP_ALERT_INTERVAL, **params
                )
            else:
                await self.notifier.notify(f"defer:{d.id}:{reason}", notify_key, min_interval=0, **params)
        return ProcessResult("deferred", reason)

    async def _defer_group_unreachable(self, d: Delivery, telegram_reason: str) -> ProcessResult:
        reason = "group_unreachable"
        self.deliveries.transition(
            d.id,
            from_statuses=(S.SENDING.value,),
            to=S.DEFERRED,
            status_reason=reason,
            next_attempt_at=iso(self.clock.now() + timedelta(minutes=backoff_minutes(reason, d.attempts))),
        )
        if d.notified_reason != reason:
            self.deliveries.update_fields(d.id, notified_reason=reason)
            await self.notifier.notify(
                f"group:{reason}:{d.occasion_date}",
                "notify_group_unreachable",
                min_interval=GROUP_ALERT_INTERVAL,
                reason=telegram_reason,
            )
        return ProcessResult("deferred", reason)

    async def _process(self, d: Delivery, *, manual: bool = False) -> ProcessResult:
        """Run one delivery through all gates. Caller must hold ``self.lock``."""
        emp = self.employees.get(d.employee_id)
        if emp is None or not emp.is_active:
            self.deliveries.transition(d.id, from_statuses=OPEN, to=S.SKIPPED, status_reason="employee_inactive")
            return ProcessResult("skipped", "employee_inactive")
        occasion = occasion_date_for(emp, d.year, self.settings.get("feb29_policy"))
        if occasion is None or occasion.isoformat() != d.occasion_date:
            self.deliveries.transition(d.id, from_statuses=OPEN, to=S.CANCELLED, status_reason="birthday_changed")
            return ProcessResult("cancelled", "birthday_changed")
        if d.occasion_date != self.now_local().date().isoformat():
            return ProcessResult("noop", "not_today")

        name = html.escape(emp.full_name)
        d = await self.ensure_text(d, emp)

        if self.settings.get_bool("approval_mode") and d.approved_by is None and not manual:
            if d.status != S.AWAITING_APPROVAL:
                self.deliveries.transition(
                    d.id,
                    from_statuses=SENDABLE_FROM,
                    to=S.AWAITING_APPROVAL,
                    approval_requested_at=iso(self.clock.now()),
                )
                markup = self.approval_markup
                await self.notifier.notify(
                    f"approval:{d.id}",
                    "notify_approval_needed",
                    min_interval=0,
                    name=name,
                    text=d.message_text or "",
                    markup_factory=(lambda lang: markup(d.id, lang)) if markup else None,
                )
            return ProcessResult("awaiting_approval")

        # ---- gates verified immediately before publication ----
        # Text generation awaited Gemini: the employee may have been deactivated, the list replaced
        # or the birthday edited meanwhile. Re-read and re-check right before claiming.
        current = self.employees.get(d.employee_id)
        if current is None or not current.is_active:
            self.deliveries.transition(d.id, from_statuses=OPEN, to=S.SKIPPED, status_reason="employee_inactive")
            return ProcessResult("skipped", "employee_inactive")
        current_occasion = occasion_date_for(current, d.year, self.settings.get("feb29_policy"))
        if current_occasion is None or current_occasion.isoformat() != d.occasion_date:
            self.deliveries.transition(d.id, from_statuses=OPEN, to=S.CANCELLED, status_reason="birthday_changed")
            return ProcessResult("cancelled", "birthday_changed")
        chat_id = self.settings.group_chat_id
        if chat_id is None:
            return await self._defer(d, "group_not_configured", "notify_group_missing")

        # ---- claim (compare-and-set) and send ----
        if not self.deliveries.transition(
            d.id, from_statuses=SENDABLE_FROM, to=S.SENDING, attempts=d.attempts + 1, chat_id=chat_id
        ):
            return ProcessResult("busy")
        # Shield the network call + bookkeeping from cancellation (graceful shutdown).
        return await asyncio.shield(self._send_claimed(d, chat_id, name))

    async def _send_claimed(self, d: Delivery, chat_id: int, name: str) -> ProcessResult:
        text = d.message_text or ""
        try:
            message_id = await self._publish(chat_id, text)
        except ChatMigratedError as exc:
            self.settings.set("group_chat_id", str(exc.new_chat_id))
            self.audit.log(None, "group_migrated", f"chat:{exc.new_chat_id}")
            self.deliveries.transition(
                d.id,
                from_statuses=(S.SENDING.value,),
                to=S.DEFERRED,
                status_reason="chat_migrated",
                next_attempt_at=iso(self.clock.now()),
            )
            return ProcessResult("deferred", "chat_migrated")
        except NotDeliveredError as exc:
            if exc.retryable:
                wait = max(exc.retry_after or 0, 60 * backoff_minutes(exc.reason, d.attempts))
                self.deliveries.transition(
                    d.id,
                    from_statuses=(S.SENDING.value,),
                    to=S.DEFERRED,
                    status_reason=exc.reason,
                    next_attempt_at=iso(self.clock.now() + timedelta(seconds=wait)),
                )
                return ProcessResult("deferred", exc.reason)
            if exc.reason in GROUP_SEND_FAILURES:
                return await self._defer_group_unreachable(d, exc.reason)
            self.deliveries.transition(d.id, from_statuses=(S.SENDING.value,), to=S.FAILED, status_reason=exc.reason)
            await self.notifier.notify(f"failed:{d.id}", "notify_failed", min_interval=0, name=name, reason=exc.reason)
            return ProcessResult("failed", exc.reason)
        except AmbiguousDeliveryError as exc:
            self.deliveries.transition(d.id, from_statuses=(S.SENDING.value,), to=S.UNCERTAIN, status_reason=exc.reason)
            await self.notifier.notify(f"uncertain:{d.id}", "notify_uncertain", min_interval=0, name=name)
            return ProcessResult("uncertain", exc.reason)
        self.deliveries.transition(
            d.id,
            from_statuses=(S.SENDING.value,),
            to=S.SENT,
            telegram_message_id=message_id,
            sent_at=iso(self.clock.now()),
            status_reason=None,
        )
        LOG.info("Birthday congratulation published (delivery %s)", d.id)
        if self.pause:
            await self._sleep(self.pause)
        return ProcessResult("sent")

    async def _publish(self, chat_id: int, text: str) -> int:
        if self.settings.get_bool("images_enabled"):
            images = self.images.active()
            if images and len(text) <= CAPTION_LIMIT:
                image = self.rng.choice(images)
                try:
                    return await self.gateway.send_photo(chat_id, image["file_id"], text)
                except NotDeliveredError as exc:
                    if exc.reason != "bad_image":
                        raise
                    # Telegram definitively rejected the stored file id (nothing was published), so a
                    # text-only greeting is safe. An *uncertain* photo send is never followed by text.
                    self.images.deactivate(int(image["id"]))
                    self.audit.log(None, "image_disabled_invalid", f"image:{image['id']}")
                    LOG.warning("Birthday image %s is no longer valid; disabled, sending text only", image["id"])
        return await self.gateway.send_message(chat_id, text)

    # ---- administrator actions --------------------------------------------
    async def approve(self, delivery_id: int, admin_id: int) -> ProcessResult:
        async with self.lock:
            d = self.deliveries.get(delivery_id)
            if d is None or d.status.value not in OPEN or not d.message_text:
                return ProcessResult("noop", "state_changed")
            to = S.APPROVED if d.status in (S.AWAITING_APPROVAL, S.PENDING) else d.status
            self.deliveries.transition(d.id, from_statuses=OPEN, to=to, approved_by=admin_id, next_attempt_at=None)
            self.audit.log(admin_id, "delivery_approve", f"delivery:{d.id}")
            if not self.settings.get_bool("auto_enabled"):
                return ProcessResult("noop", "approved_auto_disabled")
            start, end = self.window(self.now_local().date())
            if d.occasion_date == self.now_local().date().isoformat() and start <= self.now_local() <= end:
                refreshed = self.deliveries.get(d.id)
                assert refreshed is not None
                return await self._process(refreshed)
            return ProcessResult("noop", "approved_waiting")

    async def send_now(self, delivery_id: int, admin_id: int) -> ProcessResult:
        async with self.lock:
            d = self.deliveries.get(delivery_id)
            if d is None or d.status.value not in OPEN:
                return ProcessResult("noop", "state_changed")
            if d.occasion_date != self.now_local().date().isoformat():
                return ProcessResult("noop", "not_today")
            self.audit.log(admin_id, "delivery_send_now", f"delivery:{d.id}")
            if d.approved_by is None:
                self.deliveries.transition(d.id, from_statuses=OPEN, to=d.status, approved_by=admin_id)
                refreshed = self.deliveries.get(d.id)
                assert refreshed is not None
                d = refreshed
            return await self._process(d, manual=True)

    async def regenerate(self, delivery_id: int, admin_id: int) -> Delivery | None:
        async with self.lock:
            d = self.deliveries.get(delivery_id)
            if d is None or d.status.value not in OPEN:
                return None
            emp = self.employees.get(d.employee_id)
            if emp is None:
                return None
            self.audit.log(admin_id, "delivery_regenerate", f"delivery:{d.id}")
            return await self.ensure_text(d, emp, force=True)

    def set_manual_text(self, delivery_id: int, html_text: str, admin_id: int) -> bool:
        d = self.deliveries.get(delivery_id)
        if d is None or d.status.value not in OPEN:
            return False
        ok = self.deliveries.transition(
            d.id,
            from_statuses=OPEN,
            to=d.status,
            message_text=html_text,
            text_source="manual",
            approved_by=None,
        )
        if ok:
            self.audit.log(admin_id, "delivery_edit", f"delivery:{d.id}")
        return ok

    def cancel(self, delivery_id: int, admin_id: int) -> bool:
        ok = self.deliveries.transition(delivery_id, from_statuses=OPEN, to=S.CANCELLED, status_reason="admin")
        if ok:
            self.audit.log(admin_id, "delivery_cancel", f"delivery:{delivery_id}")
        return ok

    def mark_sent(self, delivery_id: int, admin_id: int) -> bool:
        ok = self.deliveries.transition(
            delivery_id,
            from_statuses=(S.UNCERTAIN.value,),
            to=S.SENT,
            status_reason="confirmed_by_admin",
            sent_at=iso(self.clock.now()),
        )
        if ok:
            self.audit.log(admin_id, "delivery_mark_sent", f"delivery:{delivery_id}")
        return ok

    def allow_retry(self, delivery_id: int, admin_id: int) -> bool:
        """After the admin has checked the group: uncertain/failed -> pending (today only)."""
        d = self.deliveries.get(delivery_id)
        if d is None or d.occasion_date != self.now_local().date().isoformat():
            return False
        ok = self.deliveries.transition(
            delivery_id,
            from_statuses=(S.UNCERTAIN.value, S.FAILED.value, S.SKIPPED.value),
            to=S.PENDING,
            status_reason="retry_by_admin",
            next_attempt_at=None,
            notified_reason=None,
        )
        if ok:
            self.audit.log(admin_id, "delivery_retry", f"delivery:{delivery_id}")
        return ok
