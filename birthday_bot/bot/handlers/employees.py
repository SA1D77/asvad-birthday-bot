"""Employee management (names and birthdays only; employees have no Telegram accounts here)."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...context import AppContext
from ...i18n import t
from ...models import Role
from ...names import derive_greeting_name, normalize_display_name, validate_name
from ...repositories import DuplicateEmployeeError
from ...services.excel_parser import parse_date_text, validate_date_parts
from ...services.export import export_employees
from ..callbacks import Cfm, Emp, Nav, is_fresh, now_minutes
from ..middlewares import IsAdmin
from ..states import AddEmployee, EditEmployee, Search
from ..ui import (
    PAGE_SIZE,
    answer_cb,
    back_button,
    cancel_keyboard,
    employee_card,
    labels,
    menu_for,
    pager,
    show,
    yes_no,
)

router = Router(name="employees")
router.message.filter(F.chat.type == "private", IsAdmin)
router.callback_query.filter(IsAdmin)

LIST_KINDS = ("all", "inactive")


def _valid_greeting(value: str) -> bool:
    return 1 <= len(value) <= 60 and not any(ch.isdigit() or ch in "<>{}[]@/\\" for ch in value)


# ---- menu & lists ------------------------------------------------------------------
@router.message(F.text.in_(labels("menu_employees")))
@router.callback_query(Nav.filter(F.to == "employees"))
async def employees_menu(event: Message | CallbackQuery, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await state.clear()
    c = ctx.employees.counts()
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_search"), callback_data=Nav(to="emp_search"))
    b.button(text=t(lang, "btn_add_employee"), callback_data=Nav(to="emp_add"))
    b.button(text=t(lang, "btn_list_all", n=c["active"]), callback_data=Nav(to="emps", arg="all"))
    b.button(text=t(lang, "btn_list_inactive", n=c["inactive"]), callback_data=Nav(to="emps", arg="inactive"))
    b.adjust(2)
    await answer_cb(event)
    await show(event, t(lang, "employees_title", **c), b.as_markup())


@router.callback_query(Nav.filter(F.to == "emps"))
async def employee_list(query: CallbackQuery, callback_data: Nav, ctx: AppContext, lang: str) -> None:
    kind = callback_data.arg if callback_data.arg in LIST_KINDS else "all"
    items, total = ctx.employees.page(kind=kind, offset=callback_data.page * PAGE_SIZE, limit=PAGE_SIZE)
    b = InlineKeyboardBuilder()
    for e in items:
        b.button(
            text=f"{e.full_name[:40]} · {e.birthday_label}",
            callback_data=Emp(act="view", id=e.id, page=callback_data.page),
        )
    b.adjust(1)
    pager(b, lang, "emps", kind, callback_data.page, total)
    b.row(back_button(lang, "employees"))
    text = t(lang, f"list_title_{kind}", n=total) + ("\n" + t(lang, "list_empty") if not items else "")
    await query.answer()
    await show(query, text, b.as_markup())


# ---- search ---------------------------------------------------------------------------
@router.callback_query(Nav.filter(F.to == "emp_search"))
async def search_start(query: CallbackQuery, lang: str, state: FSMContext) -> None:
    await state.set_state(Search.query)
    await query.answer()
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "search_prompt"), reply_markup=cancel_keyboard(lang))


@router.message(StateFilter(Search.query), F.text)
async def search_run(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    query = (message.text or "")[:60]
    results = ctx.employees.search(query)
    await state.clear()
    if not results:
        await message.answer(t(lang, "search_none"), reply_markup=menu_for(lang, role))
        return
    b = InlineKeyboardBuilder()
    for e in results:
        state_icon = "" if e.is_active else "🗄 "
        b.button(
            text=f"{state_icon}{e.full_name[:40]} · {e.birthday_label}",
            callback_data=Emp(act="view", id=e.id),
        )
    b.adjust(1)
    await message.answer(t(lang, "search_results", n=len(results)), reply_markup=menu_for(lang, role))
    await message.answer(t(lang, "search_pick"), reply_markup=b.as_markup())


# ---- card ------------------------------------------------------------------------------
def card_markup(ctx: AppContext, emp_id: int, lang: str) -> InlineKeyboardMarkup:
    e = ctx.employees.get(emp_id)
    b = InlineKeyboardBuilder()
    if e is None:
        b.row(back_button(lang, "employees"))
        return b.as_markup()
    b.button(text=t(lang, "btn_edit_name"), callback_data=Emp(act="e_name", id=e.id))
    b.button(text=t(lang, "btn_edit_greeting"), callback_data=Emp(act="e_greet", id=e.id))
    b.button(text=t(lang, "btn_edit_birthday"), callback_data=Emp(act="e_bday", id=e.id))
    b.button(text=t(lang, "btn_preview"), callback_data=Emp(act="preview", id=e.id))
    if e.is_active:
        b.button(text=t(lang, "btn_congrats"), callback_data=Emp(act="dlv", id=e.id))
        b.button(text=t(lang, "btn_deactivate"), callback_data=Emp(act="ask_deact", id=e.id))
    else:
        b.button(text=t(lang, "btn_reactivate"), callback_data=Emp(act="react", id=e.id))
    b.adjust(2)
    b.row(back_button(lang, "employees"))
    return b.as_markup()


async def render_card(event: Message | CallbackQuery, ctx: AppContext, emp_id: int, lang: str, note: str = "") -> None:
    e = ctx.employees.get(emp_id)
    if e is None:
        await answer_cb(event, t(lang, "err_not_found"), alert=True)
        return
    text = employee_card(ctx, e, lang)
    if note:
        text = note + "\n\n" + text
    await show(event, text, card_markup(ctx, emp_id, lang))


@router.callback_query(Emp.filter(F.act == "view"))
async def view(query: CallbackQuery, callback_data: Emp, ctx: AppContext, lang: str) -> None:
    await query.answer()
    await render_card(query, ctx, callback_data.id, lang)


# ---- add -------------------------------------------------------------------------------
@router.callback_query(Nav.filter(F.to == "emp_add"))
async def add_start(query: CallbackQuery, lang: str, state: FSMContext) -> None:
    await state.set_state(AddEmployee.name)
    await query.answer()
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "add_name_prompt"), reply_markup=cancel_keyboard(lang))


def _parse_name(text: str) -> tuple[str | None, str | None]:
    name = normalize_display_name(text)
    error = validate_name(name)
    return (None, error) if error else (name, None)


def _parse_birthday(ctx: AppContext, text: str) -> tuple[tuple[int, int] | None, str | None]:
    today = ctx.delivery.now_local().date()
    parts = parse_date_text(text, today)
    if parts is None:
        return None, "date_invalid"
    error = validate_date_parts(parts, today)
    if error:
        return None, error
    assert parts.day is not None and parts.month is not None
    return (parts.day, parts.month), None


@router.message(StateFilter(AddEmployee.name), F.text)
async def add_name(message: Message, lang: str, state: FSMContext) -> None:
    name, error = _parse_name(message.text or "")
    if error:
        await message.answer(t(lang, f"row_{error}"))
        return
    await state.update_data(name=name)
    await state.set_state(AddEmployee.birthday)
    await message.answer(t(lang, "add_birthday_prompt"))


@router.message(StateFilter(AddEmployee.birthday), F.text)
async def add_birthday(message: Message, ctx: AppContext, lang: str, state: FSMContext) -> None:
    parsed, error = _parse_birthday(ctx, message.text or "")
    if error or parsed is None:
        await message.answer(t(lang, f"row_{error}") + "\n" + t(lang, "add_birthday_prompt"))
        return
    await state.update_data(day=parsed[0], month=parsed[1])
    data = await state.get_data()
    await state.set_state(AddEmployee.greeting)
    suggestion = derive_greeting_name(str(data["name"]))
    await message.answer(t(lang, "add_greeting_prompt", suggestion=html.escape(suggestion)))


@router.message(StateFilter(AddEmployee.greeting), F.text)
async def add_greeting(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    data = await state.get_data()
    raw = (message.text or "").strip()
    greeting = derive_greeting_name(str(data["name"])) if raw in ("-", "—", "+") else normalize_display_name(raw)
    if not _valid_greeting(greeting):
        await message.answer(t(lang, "row_name_bad_chars"))
        return
    await state.clear()
    assert message.from_user is not None
    try:
        with ctx.db.transaction():
            emp_id = ctx.employees.add(str(data["name"]), greeting[:60], int(data["month"]), int(data["day"]))
            ctx.audit.log(message.from_user.id, "employee_add", f"employee:{emp_id}")
    except DuplicateEmployeeError:
        await message.answer(t(lang, "err_duplicate_employee"), reply_markup=menu_for(lang, role))
        return
    await message.answer(t(lang, "employee_added"), reply_markup=menu_for(lang, role))
    await render_card(message, ctx, emp_id, lang)


# ---- edit ------------------------------------------------------------------------------
_EDIT_PROMPTS = {"e_name": "edit_name_prompt", "e_greet": "edit_greeting_prompt", "e_bday": "add_birthday_prompt"}


@router.callback_query(Emp.filter(F.act.in_(set(_EDIT_PROMPTS))))
async def edit_start(query: CallbackQuery, callback_data: Emp, lang: str, state: FSMContext) -> None:
    await state.set_state(EditEmployee.value)
    await state.update_data(emp_id=callback_data.id, field=callback_data.act)
    await query.answer()
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, _EDIT_PROMPTS[callback_data.act]), reply_markup=cancel_keyboard(lang))


@router.message(StateFilter(EditEmployee.value), F.text)
async def edit_value(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    data = await state.get_data()
    emp_id, field = int(data["emp_id"]), str(data["field"])
    text = message.text or ""
    assert message.from_user is not None
    try:
        if field == "e_name":
            name, error = _parse_name(text)
            if error or name is None:
                await message.answer(t(lang, f"row_{error}"))
                return
            ctx.employees.update(emp_id, full_name=name)
        elif field == "e_greet":
            greeting = normalize_display_name(text)
            if not _valid_greeting(greeting):
                await message.answer(t(lang, "row_name_bad_chars"))
                return
            ctx.employees.update(emp_id, greeting_name=greeting)
        else:
            parsed, error = _parse_birthday(ctx, text)
            if error or parsed is None:
                await message.answer(t(lang, f"row_{error}"))
                return
            ctx.employees.update(emp_id, day=parsed[0], month=parsed[1])
    except DuplicateEmployeeError:
        await message.answer(t(lang, "err_duplicate_employee"))
        return
    except KeyError:
        await message.answer(t(lang, "err_not_found"))
        await state.clear()
        return
    ctx.audit.log(message.from_user.id, "employee_edit", f"employee:{emp_id}", field=field)
    await state.clear()
    await message.answer(t(lang, "saved"), reply_markup=menu_for(lang, role))
    await render_card(message, ctx, emp_id, lang)


# ---- (de)activation ------------------------------------------------------------------
@router.callback_query(Emp.filter(F.act == "ask_deact"))
async def ask_deactivate(query: CallbackQuery, callback_data: Emp, ctx: AppContext, lang: str) -> None:
    e = ctx.employees.get(callback_data.id)
    if e is None:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    await query.answer()
    await show(
        query,
        t(lang, "confirm_deactivate", name=html.escape(e.full_name)),
        yes_no(lang, Cfm(act="deact", id=e.id, ts=now_minutes()).pack(), Emp(act="view", id=e.id).pack()),
    )


@router.callback_query(Cfm.filter(F.act == "deact"))
async def deactivate(query: CallbackQuery, callback_data: Cfm, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    with ctx.db.transaction():
        ctx.employees.set_active(callback_data.id, False)
        ctx.audit.log(query.from_user.id, "employee_deactivate", f"employee:{callback_data.id}")
    await query.answer(t(lang, "done"))
    await render_card(query, ctx, callback_data.id, lang)


@router.callback_query(Emp.filter(F.act == "react"))
async def reactivate(query: CallbackQuery, callback_data: Emp, ctx: AppContext, lang: str) -> None:
    with ctx.db.transaction():
        ctx.employees.set_active(callback_data.id, True)
        ctx.audit.log(query.from_user.id, "employee_reactivate", f"employee:{callback_data.id}")
    await query.answer(t(lang, "done"))
    await render_card(query, ctx, callback_data.id, lang)


# ---- export --------------------------------------------------------------------------
@router.message(F.text.in_(labels("menu_export")))
async def export(message: Message, ctx: AppContext, lang: str) -> None:
    assert message.from_user is not None
    data = export_employees(ctx.employees.all(active=None), lang)
    ctx.audit.log(message.from_user.id, "export_employees")
    stamp = ctx.delivery.now_local().strftime("%Y%m%d")
    await message.answer_document(
        BufferedInputFile(data, filename=f"employees-{stamp}.xlsx"), caption=t(lang, "export_caption")
    )
