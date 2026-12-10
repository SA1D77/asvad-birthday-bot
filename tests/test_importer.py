import pytest

from birthday_bot.services.importer import ImportError_
from tests.conftest import OWNER_ID, add_employee, make_workbook

HDR = ["ФИО", "Дата рождения"]


async def preview(ctx, rows, user=OWNER_ID, mode="merge"):
    result = await ctx.importer.parse(make_workbook({"S": [HDR, *rows]}), ctx.delivery.now_local().date())
    return ctx.importer.build_plan(result, user, "test.xlsx", mode)


async def test_import_confirmation_adds_employees_and_creates_backup(ctx):
    add_employee(ctx, "Старый Сотрудник", 1, 1)
    plan = await preview(ctx, [["Новый Сотрудник", "05.05.1990"], ["Старый Сотрудник", "01.01.1980"]])
    assert len(plan.new) == 1 and plan.unchanged == 1
    assert ctx.employees.counts()["active"] == 1  # preview changes nothing
    outcome = await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert outcome.added == 1
    assert outcome.backup_file and outcome.backup_file.startswith("birthday-")
    assert ctx.employees.counts()["active"] == 2
    assert ctx.batches.get(plan.batch_id)["status"] == "applied"


async def test_import_cancellation(ctx):
    plan = await preview(ctx, [["Новый Сотрудник", "05.05.1990"]])
    ctx.importer.cancel(plan.batch_id, OWNER_ID)
    with pytest.raises(ImportError_):
        await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert ctx.employees.counts()["active"] == 0
    assert ctx.batches.get(plan.batch_id)["status"] == "cancelled"


async def test_other_user_cannot_apply_plan(ctx):
    plan = await preview(ctx, [["Новый Сотрудник", "05.05.1990"]])
    with pytest.raises(ImportError_):
        await ctx.importer.apply(plan.batch_id, 999)


async def test_date_update_preserves_history(ctx):
    emp_id = add_employee(ctx, "Примеров Даврон", 1, 1)
    ctx.deliveries.ensure(emp_id, "2026-01-01")
    plan = await preview(ctx, [["ПРИМЕРОВ ДАВРОН", "02.02.1990"]])
    assert len(plan.date_changes) == 1
    await ctx.importer.apply(plan.batch_id, OWNER_ID)
    emp = ctx.employees.get(emp_id)
    assert (emp.birth_day, emp.birth_month) == (2, 2)
    assert emp.id == emp_id  # updated in place, not re-created
    assert ctx.deliveries.for_employee_year(emp_id, 2026) is not None  # history preserved


async def test_missing_employees_are_never_deleted(ctx):
    for i, name in enumerate(["Один Первый", "Два Второй", "Три Третий"], start=1):
        add_employee(ctx, name, i, 1)
    plan = await preview(ctx, [["Один Первый", "01.01.1990"]])  # merge mode
    assert len(plan.missing) == 2
    assert plan.deactivate == []  # merge mode never deactivates anyone
    await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert ctx.employees.counts()["active"] == 3
    assert len(ctx.employees.all(active=None)) == 3


async def test_replace_mode_deactivates_missing_without_deleting(ctx):
    for i, name in enumerate(["Один Первый", "Два Второй", "Три Третий"], start=1):
        add_employee(ctx, name, i, 1)
    plan = await preview(ctx, [["Один Первый", "01.01.1990"], ["Два Второй", "02.01.1990"]], mode="replace")
    assert [e.full_name for e in plan.deactivate] == ["Три Третий"]
    outcome = await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert outcome.deactivated == 1 and outcome.backup_file
    assert ctx.employees.counts() == {"active": 2, "inactive": 1}
    assert len(ctx.employees.all(active=None)) == 3  # nobody deleted


async def test_transaction_rollback_on_failure(ctx, monkeypatch):
    add_employee(ctx, "Есть Уже", 1, 1)
    plan = await preview(ctx, [["Новый Один", "05.05.1990"], ["Новый Два", "06.05.1990"]])
    original_add = ctx.employees.add
    calls = {"n": 0}

    def flaky_add(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return original_add(*args, **kwargs)

    monkeypatch.setattr(ctx.employees, "add", flaky_add)
    with pytest.raises(ImportError_) as exc:
        await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert exc.value.code == "import_apply_failed"
    assert [e.full_name for e in ctx.employees.all()] == ["Есть Уже"]  # first insert rolled back
    assert ctx.batches.get(plan.batch_id)["status"] == "failed"


async def test_stale_preview_rejected(ctx):
    plan = await preview(ctx, [["Новый Сотрудник", "05.05.1990"]])
    add_employee(ctx, "Параллельное Изменение", 3, 3)
    with pytest.raises(ImportError_) as exc:
        await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert exc.value.code == "import_stale"


async def test_namesakes_are_reported_not_merged(ctx):
    add_employee(ctx, "Демоев Али", 1, 1)
    add_employee(ctx, "Демоев Али", 2, 2)
    plan = await preview(ctx, [["Демоев Али", "03.03.1990"]])
    assert len(plan.ambiguous) == 1
    assert plan.change_count == 0


async def test_reactivation_of_inactive_employee(ctx):
    emp_id = add_employee(ctx, "Вернулся Снова", 4, 4)
    ctx.employees.set_active(emp_id, False)
    plan = await preview(ctx, [["Вернулся Снова", "04.04.1990"]])
    assert len(plan.reactivate) == 1
    await ctx.importer.apply(plan.batch_id, OWNER_ID)
    assert ctx.employees.get(emp_id).is_active
