from datetime import timedelta

import pytest

from birthday_bot.models import Membership, Role
from birthday_bot.services.linking import LinkError, format_code
from birthday_bot.services.telegram_gateway import MembershipCheck
from tests.conftest import OWNER_ID, add_employee


async def test_registration_code_happy_path(ctx, gateway):
    emp_id = add_employee(ctx, "Примеров Даврон", 10, 12)
    code, _ = ctx.linking.create_code(emp_id, OWNER_ID)
    stored = ctx.db.scalar("SELECT code_hash FROM registration_codes")
    assert code not in stored  # only a keyed hash is stored
    result = await ctx.linking.redeem(777, format_code(code).lower())  # case/dash-insensitive
    assert result.employee_id == emp_id
    assert ctx.employees.get(emp_id).telegram_user_id == 777
    assert ctx.employees.get(emp_id).membership_status == "member"
    assert ctx.role(777) == Role.EMPLOYEE


async def test_code_is_single_use(ctx):
    emp_id = add_employee(ctx, "Примеров Даврон", 10, 12)
    code, _ = ctx.linking.create_code(emp_id, OWNER_ID)
    await ctx.linking.redeem(777, code)
    with pytest.raises(LinkError) as exc:
        await ctx.linking.redeem(888, code)
    assert exc.value.code == "code_used"


async def test_code_expiration(ctx, clock):
    emp_id = add_employee(ctx, "Примеров Даврон", 10, 12)
    code, _ = ctx.linking.create_code(emp_id, OWNER_ID)
    clock.set(clock.now() + timedelta(hours=73))
    with pytest.raises(LinkError) as exc:
        await ctx.linking.redeem(777, code)
    assert exc.value.code == "code_expired"


async def test_new_code_revokes_previous(ctx):
    emp_id = add_employee(ctx, "Примеров Даврон", 10, 12)
    old, _ = ctx.linking.create_code(emp_id, OWNER_ID)
    ctx.linking.create_code(emp_id, OWNER_ID)
    with pytest.raises(LinkError) as exc:
        await ctx.linking.redeem(777, old)
    assert exc.value.code == "code_invalid"


async def test_brute_force_rate_limited(ctx):
    for _ in range(5):
        with pytest.raises(LinkError):
            await ctx.linking.redeem(777, "AAAAABBBBB")
    with pytest.raises(LinkError) as exc:
        await ctx.linking.redeem(777, "AAAAABBBBB")
    assert exc.value.code == "too_many_attempts"


async def test_cannot_claim_second_identity(ctx):
    a = add_employee(ctx, "Первый Сотрудник", 1, 1)
    b = add_employee(ctx, "Второй Сотрудник", 2, 2)
    code_a, _ = ctx.linking.create_code(a, OWNER_ID)
    code_b, _ = ctx.linking.create_code(b, OWNER_ID)
    await ctx.linking.redeem(777, code_a)
    with pytest.raises(LinkError) as exc:
        await ctx.linking.redeem(777, code_b)  # same Telegram user cannot take another employee
    assert exc.value.code == "user_already_linked"


async def test_cannot_create_code_for_linked_employee(ctx):
    emp_id = add_employee(ctx, "Связанный Сотрудник", 1, 1, link_user=600)
    with pytest.raises(LinkError) as exc:
        ctx.linking.create_code(emp_id, OWNER_ID)
    assert exc.value.code == "employee_already_linked"


async def test_admin_link_and_conflicts(ctx, gateway):
    a = add_employee(ctx, "Первый Сотрудник", 1, 1)
    b = add_employee(ctx, "Второй Сотрудник", 2, 2)
    gateway.membership_map[900] = MembershipCheck(Membership.NOT_MEMBER)
    check = await ctx.linking.admin_link(a, 900, OWNER_ID)
    assert check.status == Membership.NOT_MEMBER
    assert ctx.employees.get(a).membership_status == "not_member"
    with pytest.raises(LinkError):
        await ctx.linking.admin_link(b, 900, OWNER_ID)
    assert ctx.linking.unlink(a, OWNER_ID)
    assert ctx.employees.get(a).telegram_user_id is None
    assert ctx.db.scalar("SELECT COUNT(*) FROM audit_log WHERE action IN ('link_admin','unlink')") == 2


async def test_unknown_membership_is_not_persisted(ctx, gateway):
    a = add_employee(ctx, "Первый Сотрудник", 1, 1, link_user=901)
    ctx.links.set_membership(a, Membership.MEMBER)
    gateway.membership_map[901] = MembershipCheck(Membership.UNKNOWN, "api_unavailable")
    check = await ctx.linking.refresh_membership(a)
    assert check.status == Membership.UNKNOWN
    assert ctx.employees.get(a).membership_status == "member"  # temporary failure != left the group


async def test_member_events(ctx):
    a = add_employee(ctx, "Первый Сотрудник", 1, 1, link_user=902)
    assert ctx.linking.on_member_event(902, False) == a
    assert ctx.employees.get(a).membership_status == "not_member"
    assert ctx.linking.on_member_event(12345, True) is None  # unknown users are ignored
