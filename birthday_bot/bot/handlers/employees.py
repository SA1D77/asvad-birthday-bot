"""Employee management and Telegram account linking."""

from __future__ import annotations

import asyncio
import html
import time

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...context import AppContext
from ...i18n import t
from ...models import Membership, Role
from ...names import derive_greeting_name, normalize_display_name, validate_name
from ...repositories import DuplicateEmployeeError
from ...services.excel_parser import parse_date_text, validate_date_parts
from ...services.export import export_employees
from ...services.linking import LinkError, format_code
from ..callbacks import Cfm, Emp, Nav, is_fresh, now_minutes
from ..middlewares import IsAdmin
from ..states import AddEmployee, EditEmployee, ManualLink, Search
from ..ui import (
    PAGE_SIZE,
    answer_cb,
    back_button,
    cancel_keyboard,
    employee_card,
    labels,
    link_icon,
    menu_for,
    pager,
    pick_user_keyboard,
    show,
    yes_no,
)

router = Router(name="employees")
router.message.filter(F.chat.type == "private", IsAdmin)
router.callback_query.filter(IsAdmin)

LIST_KINDS = ("all", "unlinked", "not_member", "inactive")
_check_all_last: dict[int, float] = {}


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
    b.button(text=t(lang, "btn_list_unlinked", n=c["unlinked"]), callback_data=Nav(to="emps", arg="unlinked"))
    b.button(
        text=t(lang, "btn_list_not_member", n=c["linked"] - c["members"]),
        callback_data=Nav(to="emps", arg="not_member"),
    )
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
            text=f"{link_icon(e)} {e.full_name[:40]} · {e.birthday_label}",
            callback_data=Emp(act="view", id=e.id, page=callback_data.page),
        )
    b.adjust(1)
    pager(b, lang, "emps", kind, callback_data.page, total)
    b.row(back_button(lang, "employees"))
    text = t(lang, f"list_title_{kind}", n=total) + ("\n" + t(lang, "list_empty") if not items else "")
    text += "\n\n" + t(lang, "legend_links")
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
            text=f"{state_icon}{link_icon(e)} {e.full_name[:40]} · {e.birthday_label}",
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
        if e.linked:
            b.button(text=t(lang, "btn_check_member"), callback_data=Emp(act="check", id=e.id))
            b.button(text=t(lang, "btn_unlink"), callback_data=Emp(act="ask_unlink", id=e.id))
        else:
            b.button(text=t(lang, "btn_reg_code"), callback_data=Emp(act="code", id=e.id))
            b.button(text=t(lang, "btn_link_manual"), callback_data=Emp(act="link", id=e.id))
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


# ---- linking -------------------------------------------------------------------------------
@router.message(F.text.in_(labels("menu_linking")))
@router.callback_query(Nav.filter(F.to == "linking"))
async def linking_menu(event: Message | CallbackQuery, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await state.clear()
    c = ctx.employees.counts()
    group = ctx.settings.get("group_title") or (str(ctx.settings.group_chat_id or "") or t(lang, "not_set"))
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_list_unlinked", n=c["unlinked"]), callback_data=Nav(to="emps", arg="unlinked"))
    b.button(
        text=t(lang, "btn_list_not_member", n=c["linked"] - c["members"]),
        callback_data=Nav(to="emps", arg="not_member"),
    )
    b.button(text=t(lang, "btn_check_all"), callback_data=Nav(to="check_all"))
    b.adjust(1)
    await answer_cb(event)
    await show(event, t(lang, "linking_title", group=html.escape(group), **c), b.as_markup())


@router.callback_query(Emp.filter(F.act == "code"))
async def registration_code(query: CallbackQuery, callback_data: Emp, ctx: AppContext, lang: str) -> None:
    try:
        code, expires = ctx.linking.create_code(callback_data.id, query.from_user.id)
    except LinkError as exc:
        await query.answer(t(lang, f"link_err_{exc.code}", _default=t(lang, "err_generic")), show_alert=True)
        return
    e = ctx.employees.get(callback_data.id)
    await query.answer()
    link = f"https://t.me/{ctx.bot_username}?start=reg_{code}" if ctx.bot_username else ""
    local_exp = _local(ctx, expires)
    if isinstance(query.message, Message):
        await query.message.answer(
            t(
                lang,
                "reg_code_created",
                name=html.escape(e.full_name if e else ""),
                code=format_code(code),
                link=html.escape(link),
                expires=local_exp,
            )
        )


def _local(ctx: AppContext, iso_value: str) -> str:
    from ...clock import parse_iso

    dt = parse_iso(iso_value)
    return dt.astimezone(ctx.config.tz).strftime("%d.%m.%Y %H:%M") if dt else iso_value


@router.callback_query(Emp.filter(F.act == "link"))
async def manual_link_start(query: CallbackQuery, callback_data: Emp, lang: str, state: FSMContext) -> None:
    await state.set_state(ManualLink.user)
    await state.update_data(emp_id=callback_data.id)
    await query.answer()
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "link_manual_prompt"), reply_markup=pick_user_keyboard(lang, 1))


@router.message(StateFilter(ManualLink.user), F.users_shared | F.text.regexp(r"^\s*\d{4,15}\s*$"))
async def manual_link_receive(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    if message.users_shared and message.users_shared.users:
        user_id = message.users_shared.users[0].user_id
    else:
        user_id = int((message.text or "0").strip())
    data = await state.get_data()
    await state.clear()
    assert message.from_user is not None
    emp_id = int(data["emp_id"])
    try:
        check = await ctx.linking.admin_link(emp_id, user_id, message.from_user.id)
    except LinkError as exc:
        await message.answer(
            t(lang, f"link_err_{exc.code}", _default=t(lang, "err_generic")), reply_markup=menu_for(lang, role)
        )
        return
    ctx.delivery.reschedule_now(emp_id)
    note = t(lang, "link_done")
    if check is not None:
        note += "\n" + t(lang, f"membership_{check.status.value}")
    await message.answer(note, reply_markup=menu_for(lang, role))
    await render_card(message, ctx, emp_id, lang)


@router.message(StateFilter(ManualLink.user))
async def manual_link_invalid(message: Message, lang: str) -> None:
    await message.answer(t(lang, "link_manual_invalid"))


@router.callback_query(Emp.filter(F.act == "ask_unlink"))
async def ask_unlink(query: CallbackQuery, callback_data: Emp, ctx: AppContext, lang: str) -> None:
    e = ctx.employees.get(callback_data.id)
    if e is None:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    await query.answer()
    await show(
        query,
        t(lang, "confirm_unlink", name=html.escape(e.full_name)),
        yes_no(lang, Cfm(act="unlink", id=e.id, ts=now_minutes()).pack(), Emp(act="view", id=e.id).pack()),
    )


@router.callback_query(Cfm.filter(F.act == "unlink"))
async def unlink(query: CallbackQuery, callback_data: Cfm, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    ok = ctx.linking.unlink(callback_data.id, query.from_user.id)
    await query.answer(t(lang, "done" if ok else "err_state_changed"))
    await render_card(query, ctx, callback_data.id, lang)


@router.callback_query(Emp.filter(F.act == "check"))
async def check_membership(query: CallbackQuery, callback_data: Emp, ctx: AppContext, lang: str) -> None:
    if ctx.settings.group_chat_id is None:
        await query.answer(t(lang, "group_not_set"), show_alert=True)
        return
    check = await ctx.linking.refresh_membership(callback_data.id)
    await query.answer()
    note = t(lang, f"membership_{check.status.value}") if check else t(lang, "err_generic")
    if check is not None and check.status == Membership.UNKNOWN:
        note += " " + t(lang, f"reason_membership_{check.reason}", _default="")
    await render_card(query, ctx, callback_data.id, lang, note)


@router.callback_query(Nav.filter(F.to == "check_all"))
async def check_all(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    if ctx.settings.group_chat_id is None:
        await query.answer(t(lang, "group_not_set"), show_alert=True)
        return
    last = _check_all_last.get(query.from_user.id, 0)
    if time.monotonic() - last < 300:
        await query.answer(t(lang, "rate_limited"), show_alert=True)
        return
    _check_all_last[query.from_user.id] = time.monotonic()
    await query.answer(t(lang, "checking"))
    counts = {"member": 0, "not_member": 0, "unknown": 0}
    for row in ctx.links.linked_active():
        check = await ctx.linking.refresh_membership(int(row["employee_id"]))
        counts[check.status.value if check else "unknown"] += 1
        await asyncio.sleep(0.2)  # stay far below Bot API limits
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "check_all_done", **counts))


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
