import asyncio
from datetime import UTC, datetime

from birthday_bot.context import build_context
from birthday_bot.models import DeliveryStatus, Membership
from birthday_bot.services.delivery import occasion_date_for
from birthday_bot.services.gemini import GeminiClient
from birthday_bot.services.telegram_gateway import (
    AmbiguousDeliveryError,
    MembershipCheck,
    NotDeliveredError,
)
from tests.conftest import GROUP_ID, OWNER_ID, FakeGenerate, add_employee, local

S = DeliveryStatus


def enable(ctx, **extra):
    ctx.settings.set("auto_enabled", "1")
    for k, v in extra.items():
        ctx.settings.set(k, v)


def status_of(ctx, emp_id, year=2026):
    d = ctx.deliveries.for_employee_year(emp_id, year)
    return d.status if d else None


async def test_disabled_auto_sends_nothing(ctx, gateway, clock):
    add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    clock.set(local(2026, 12, 10, 9, 5))
    await ctx.delivery.tick()
    assert gateway.group_messages == []


async def test_sends_at_scheduled_time_only_once(ctx, gateway, clock):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    add_employee(ctx, "Не Именинник", 11, 12, link_user=501)
    enable(ctx)
    clock.set(local(2026, 12, 10, 8, 59))
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    await ctx.delivery.tick()
    clock.set(local(2026, 12, 10, 12, 0))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1
    chat, text = gateway.group_messages[0]
    assert chat == GROUP_ID
    assert "Даврон" in text and "ASVAD Logistics" in text
    assert "1990" not in text
    assert status_of(ctx, emp) == S.SENT


async def test_timezone_handling_uses_tashkent(ctx, gateway, clock):
    add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    enable(ctx)
    # 03:59 UTC == 08:59 Tashkent (UTC+5): not yet
    clock.set(datetime(2026, 12, 10, 3, 59, tzinfo=UTC))
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    # 04:00 UTC == 09:00 Tashkent
    clock.set(datetime(2026, 12, 10, 4, 0, tzinfo=UTC))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1
    # 23:30 UTC on Dec 9 is already Dec 10 04:30 in Tashkent: before send time, and date is the 10th
    assert ctx.delivery.now_local().date().isoformat() == "2026-12-10"


async def test_multiple_birthdays_separate_messages(ctx, gateway, clock):
    add_employee(ctx, "Первый Именинник", 10, 12, link_user=500)
    add_employee(ctx, "Второй Именинник", 10, 12, link_user=501)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 2
    assert "Именинник" in gateway.group_messages[0][1]
    assert gateway.group_messages[0][1] != gateway.group_messages[1][1]


async def test_feb29_policies(ctx, gateway, clock):
    emp = add_employee(ctx, "Високосный Человек", 29, 2, link_user=500)
    e = ctx.employees.get(emp)
    assert occasion_date_for(e, 2027, "feb28").isoformat() == "2027-02-28"
    assert occasion_date_for(e, 2027, "mar1").isoformat() == "2027-03-01"
    assert occasion_date_for(e, 2027, "skip") is None
    assert occasion_date_for(e, 2028, "feb28").isoformat() == "2028-02-29"

    enable(ctx, feb29_policy="feb28")
    clock.set(local(2027, 2, 28, 9, 0))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1

    enable(ctx, feb29_policy="skip")
    clock.set(local(2029, 2, 28, 9, 0))
    await ctx.delivery.tick()
    clock.set(local(2029, 3, 1, 9, 0))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1


async def test_unlinked_employee_is_deferred_then_sent_after_linking(ctx, gateway, clock):
    emp = add_employee(ctx, "Без Телеграма", 10, 12)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    assert status_of(ctx, emp) == S.DEFERRED
    assert any("Без Телеграма" in m for _, m in gateway.direct_messages)  # admins notified
    await ctx.linking.admin_link(emp, 700, OWNER_ID)
    ctx.delivery.reschedule_now(emp)
    clock.set(local(2026, 12, 10, 9, 1))
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1
    assert status_of(ctx, emp) == S.SENT


async def test_employee_who_left_group_is_not_congratulated(ctx, gateway, clock):
    emp = add_employee(ctx, "Ушедший Сотрудник", 10, 12, link_user=500)
    gateway.membership_map[500] = MembershipCheck(Membership.NOT_MEMBER)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    assert ctx.employees.get(emp).membership_status == "not_member"
    # window closes -> final skip, still nothing published
    clock.set(local(2026, 12, 10, 17, 1))
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.SKIPPED
    assert gateway.group_messages == []


async def test_membership_api_failure_defers_instead_of_skipping(ctx, gateway, clock):
    emp = add_employee(ctx, "Сотрудник Проверка", 10, 12, link_user=500)
    gateway.membership_map[500] = MembershipCheck(Membership.UNKNOWN, "api_unavailable")
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    d = ctx.deliveries.for_employee_year(emp, 2026)
    assert d.status == S.DEFERRED and d.status_reason == "membership_api_unavailable"
    # Telegram recovers; after the backoff the delivery goes out
    gateway.membership_map.pop(500)
    clock.set(local(2026, 12, 10, 9, 10))
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.SENT


async def test_membership_verified_immediately_before_publication(ctx, gateway, clock):
    add_employee(ctx, "Сотрудник Проверка", 10, 12, link_user=500)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert gateway.membership_calls == 1


async def test_ambiguous_outcome_is_never_retried_automatically(ctx, gateway, clock):
    emp = add_employee(ctx, "Сотрудник Сеть", 10, 12, link_user=500)
    gateway.send_errors.append(AmbiguousDeliveryError("network"))
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    clock.set(local(2026, 12, 10, 9, 30))
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.UNCERTAIN
    assert gateway.group_messages == []
    assert any("❓" in m for _, m in gateway.direct_messages)
    # admin checked the group and allows a retry
    d = ctx.deliveries.for_employee_year(emp, 2026)
    assert ctx.delivery.allow_retry(d.id, OWNER_ID)
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.SENT


async def test_mark_sent_after_manual_check(ctx, gateway, clock):
    emp = add_employee(ctx, "Сотрудник Сеть", 10, 12, link_user=500)
    gateway.send_errors.append(AmbiguousDeliveryError("server_error"))
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    d = ctx.deliveries.for_employee_year(emp, 2026)
    assert ctx.delivery.mark_sent(d.id, OWNER_ID)
    assert status_of(ctx, emp) == S.SENT


async def test_definitely_not_sent_is_retried(ctx, gateway, clock):
    emp = add_employee(ctx, "Сотрудник Сеть", 10, 12, link_user=500)
    gateway.send_errors.append(NotDeliveredError("connect_failed", retryable=True))
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.DEFERRED
    clock.set(local(2026, 12, 10, 9, 5))
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.SENT
    assert len(gateway.group_messages) == 1


async def test_permanent_failure_marks_failed(ctx, gateway, clock):
    emp = add_employee(ctx, "Сотрудник Сеть", 10, 12, link_user=500)
    gateway.send_errors.append(NotDeliveredError("bad_request", retryable=False))
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.FAILED


async def test_restart_does_not_resend(ctx, gateway, clock, config, db):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    # simulate a process restart: brand new services on the same database
    restarted = build_context(
        config, db, gateway, clock=clock, gemini=GeminiClient("", "m", 5, 0, generate_fn=FakeGenerate())
    )
    restarted.delivery.pause = 0
    await restarted.delivery.recover_after_restart()
    await restarted.delivery.tick()
    assert len(gateway.group_messages) == 1
    assert status_of(restarted, emp) == S.SENT


async def test_crash_while_sending_becomes_uncertain(ctx, gateway, clock):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    d = ctx.deliveries.ensure(emp, "2026-12-10")
    ctx.deliveries.transition(d.id, from_statuses=("pending",), to=S.SENDING)
    clock.set(local(2026, 12, 10, 9, 0))
    enable(ctx)
    await ctx.delivery.recover_after_restart()
    await ctx.delivery.tick()
    assert status_of(ctx, emp) == S.UNCERTAIN
    assert gateway.group_messages == []


async def test_recovers_missed_run_within_same_day_window(ctx, gateway, clock):
    add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    enable(ctx)
    clock.set(local(2026, 12, 10, 13, 30))  # bot was down at 09:00, back at 13:30 (< 09:00 + 8h)
    await ctx.delivery.recover_after_restart()
    await ctx.delivery.tick()
    assert len(gateway.group_messages) == 1


async def test_no_late_publication_outside_window_or_for_past_days(ctx, gateway, clock):
    add_employee(ctx, "Вчерашний Именинник", 9, 12, link_user=500)
    add_employee(ctx, "Сегодняшний Именинник", 10, 12, link_user=501)
    enable(ctx)
    ctx.settings.set("last_processed_date", "2026-12-08")
    clock.set(local(2026, 12, 10, 18, 0))  # after 09:00 + 8h window
    await ctx.delivery.recover_after_restart()
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    assert any("Вчерашний Именинник" in m for _, m in gateway.direct_messages)  # reported as missed


async def test_concurrent_execution_sends_once(ctx, gateway, clock):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    d = ctx.deliveries.ensure(emp, "2026-12-10")
    await asyncio.gather(ctx.delivery.tick(), ctx.delivery.tick(), ctx.delivery.send_now(d.id, OWNER_ID))
    assert len(gateway.group_messages) == 1


async def test_compare_and_set_claim_prevents_double_send(ctx):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    d = ctx.deliveries.ensure(emp, "2026-12-10")
    assert ctx.deliveries.transition(d.id, from_statuses=("pending",), to=S.SENDING)
    assert not ctx.deliveries.transition(d.id, from_statuses=("pending",), to=S.SENDING)


async def test_approval_mode(ctx, gateway, clock):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    enable(ctx, approval_mode="1")
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    assert status_of(ctx, emp) == S.AWAITING_APPROVAL
    assert any("согласование" in m.lower() for _, m in gateway.direct_messages)
    d = ctx.deliveries.for_employee_year(emp, 2026)
    result = await ctx.delivery.approve(d.id, OWNER_ID)
    assert result.outcome == "sent"
    assert len(gateway.group_messages) == 1


async def test_manual_edit_and_regenerate(ctx, gateway, clock):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    d = ctx.delivery.prepare(emp, ctx.delivery.now_local().date())
    assert ctx.delivery.set_manual_text(d.id, "Свой &lt;текст&gt; поздравления", OWNER_ID)
    assert ctx.deliveries.get(d.id).text_source == "manual"
    regenerated = await ctx.delivery.regenerate(d.id, OWNER_ID)
    assert regenerated.text_source in ("ai", "fallback")
    clock.set(local(2026, 12, 10, 9, 0))
    result = await ctx.delivery.send_now(d.id, OWNER_ID)
    assert result.outcome == "sent"


async def test_cancelled_delivery_is_not_sent(ctx, gateway, clock):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    d = ctx.delivery.prepare(emp, ctx.delivery.now_local().date())
    assert ctx.delivery.cancel(d.id, OWNER_ID)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert gateway.group_messages == []


async def test_preview_does_not_touch_deliveries(ctx, clock):
    add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    composed = await ctx.composer.compose("Даврон", "ru")
    assert "Даврон" in composed.html
    assert ctx.db.scalar("SELECT COUNT(*) FROM deliveries") == 0


async def test_deactivated_employee_skipped(ctx, gateway, clock):
    emp = add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    ctx.delivery.prepare(emp, ctx.delivery.now_local().date())
    ctx.employees.set_active(emp, False)
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert gateway.group_messages == []
    assert status_of(ctx, emp) == S.SKIPPED


async def test_group_migration_updates_chat_id(ctx, gateway, clock):
    from birthday_bot.services.telegram_gateway import ChatMigratedError

    add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    gateway.send_errors.append(ChatMigratedError(-100999))
    enable(ctx)
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert ctx.settings.group_chat_id == -100999
    await ctx.delivery.tick()
    assert gateway.group_messages[0][0] == -100999


async def test_image_attached_when_enabled(ctx, gateway, clock):
    add_employee(ctx, "Примеров Даврон", 10, 12, link_user=500)
    ctx.images.add("file-id-1", "uniq-1", OWNER_ID)
    enable(ctx, images_enabled="1")
    clock.set(local(2026, 12, 10, 9, 0))
    await ctx.delivery.tick()
    assert len(gateway.photos) == 1 and gateway.photos[0][1] == "file-id-1"
