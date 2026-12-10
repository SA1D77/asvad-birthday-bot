"""Today / upcoming birthdays, delivery cards (approve, edit, regenerate, send), history."""

from __future__ import annotations

import html
from datetime import date, timedelta

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...context import AppContext
from ...i18n import t
from ...models import Employee, Role
from ...services.delivery import birthdays_today_policy, occasion_date_for
from ...services.greetings import manual_text_to_html
from ..callbacks import Cfm, Dlv, Emp, Nav, is_fresh, now_minutes
from ..middlewares import IsAdmin
from ..states import EditDelivery
from ..ui import (
    PAGE_SIZE,
    answer_cb,
    back_button,
    cancel_keyboard,
    delivery_buttons,
    delivery_card,
    labels,
    link_icon,
    menu_for,
    pager,
    show,
    status_label,
    yes_no,
)

router = Router(name="deliveries")
router.message.filter(F.chat.type == "private", IsAdmin)
router.callback_query.filter(IsAdmin)

PREPARE_DAYS_AHEAD = 7


# ---- today -----------------------------------------------------------------
@router.message(F.text.in_(labels("menu_today")))
@router.callback_query(Nav.filter(F.to == "today"))
async def today(event: Message | CallbackQuery, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await state.clear()
    now = ctx.delivery.now_local()
    people = birthdays_today_policy(ctx.employees, now.date(), ctx.settings.get("feb29_policy"))
    start, end = ctx.delivery.window(now.date())
    lines = [t(lang, "today_title", date=f"{now:%d.%m.%Y}")]
    auto = ctx.settings.get_bool("auto_enabled")
    lines.append(
        t(lang, "today_schedule", start=f"{start:%H:%M}", end=f"{end:%H:%M}", auto=t(lang, "on" if auto else "off"))
    )
    b = InlineKeyboardBuilder()
    if not people:
        lines.append("\n" + t(lang, "today_none"))
    for emp in people:
        d = ctx.deliveries.for_employee_year(emp.id, now.year)
        st = status_label(lang, d.status.value) if d else t(lang, "st_not_created")
        lines.append(f"{link_icon(emp)} {html.escape(emp.full_name)} — {st}")
        b.button(text=f"{link_icon(emp)} {emp.full_name[:40]}", callback_data=Emp(act="dlv", id=emp.id))
    b.adjust(1)
    lines.append("\n" + t(lang, "legend_links"))
    await answer_cb(event)
    await show(event, "\n".join(lines), b.as_markup())


# ---- upcoming ----------------------------------------------------------------
def upcoming_list(ctx: AppContext, start: date, days: int) -> list[tuple[date, Employee]]:
    policy = ctx.settings.get("feb29_policy")
    out: list[tuple[date, Employee]] = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        out.extend((day, e) for e in birthdays_today_policy(ctx.employees, day, policy))
    return out


@router.message(F.text.in_(labels("menu_upcoming")))
@router.callback_query(Nav.filter(F.to == "upcoming"))
async def upcoming(
    event: Message | CallbackQuery, ctx: AppContext, lang: str, state: FSMContext, callback_data: Nav | None = None
) -> None:
    await state.clear()
    page = callback_data.page if callback_data else 0
    items = upcoming_list(ctx, ctx.delivery.now_local().date() + timedelta(days=1), 30)
    chunk = items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    lines = [t(lang, "upcoming_title", days=30)]
    b = InlineKeyboardBuilder()
    if not items:
        lines.append(t(lang, "upcoming_none"))
    for day, emp in chunk:
        lines.append(f"{day:%d.%m} {link_icon(emp)} {html.escape(emp.full_name)}")
        b.button(text=f"{day:%d.%m} {emp.full_name[:36]}", callback_data=Emp(act="view", id=emp.id))
    b.adjust(1)
    pager(b, lang, "upcoming", "", page, len(items))
    lines.append("\n" + t(lang, "legend_links"))
    await answer_cb(event)
    await show(event, "\n".join(lines), b.as_markup())


# ---- delivery card -------------------------------------------------------------
@router.callback_query(Emp.filter(F.act == "dlv"))
async def open_for_employee(query: CallbackQuery, callback_data: Emp, ctx: AppContext, lang: str) -> None:
    emp = ctx.employees.get(callback_data.id)
    if emp is None or not emp.is_active:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    today = ctx.delivery.now_local().date()
    policy = ctx.settings.get("feb29_policy")
    occasion = occasion_date_for(emp, today.year, policy)
    if occasion is None or occasion < today:
        occasion = occasion_date_for(emp, today.year + 1, policy)
    if occasion is None or (occasion - today).days > PREPARE_DAYS_AHEAD:
        await query.answer(t(lang, "dlv_too_early", days=PREPARE_DAYS_AHEAD), show_alert=True)
        return
    d = ctx.delivery.prepare(emp.id, occasion)
    if not d.message_text and d.status.value in ("pending", "deferred", "approved", "awaiting_approval"):
        await query.answer(t(lang, "generating"))
        async with ctx.delivery.lock:
            d = await ctx.delivery.ensure_text(d, emp)
    else:
        await query.answer()
    await show(query, delivery_card(ctx, d, emp, lang), delivery_buttons(ctx, d, lang))


async def _render(query: CallbackQuery, ctx: AppContext, delivery_id: int, lang: str, note: str = "") -> None:
    d = ctx.deliveries.get(delivery_id)
    if d is None:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    emp = ctx.employees.get(d.employee_id)
    text = delivery_card(ctx, d, emp, lang)
    if note:
        text = note + "\n\n" + text
    await show(query, text[:4000], delivery_buttons(ctx, d, lang))


@router.callback_query(Dlv.filter(F.act == "view"))
async def view(query: CallbackQuery, callback_data: Dlv, ctx: AppContext, lang: str) -> None:
    await query.answer()
    await _render(query, ctx, callback_data.id, lang)


@router.callback_query(Dlv.filter(F.act == "regen"))
async def regenerate(query: CallbackQuery, callback_data: Dlv, ctx: AppContext, lang: str) -> None:
    await query.answer(t(lang, "generating"))
    d = await ctx.delivery.regenerate(callback_data.id, query.from_user.id)
    await _render(query, ctx, callback_data.id, lang, "" if d is not None else t(lang, "err_state_changed"))


@router.callback_query(Dlv.filter(F.act == "approve"))
async def approve(query: CallbackQuery, callback_data: Dlv, ctx: AppContext, lang: str) -> None:
    await query.answer()
    result = await ctx.delivery.approve(callback_data.id, query.from_user.id)
    await _render(query, ctx, callback_data.id, lang, t(lang, f"result_{result.outcome}", _default=t(lang, "done")))


@router.callback_query(Dlv.filter(F.act == "test"))
async def test_to_me(query: CallbackQuery, callback_data: Dlv, ctx: AppContext, lang: str) -> None:
    d = ctx.deliveries.get(callback_data.id)
    if d is None or not d.message_text:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    await query.answer(t(lang, "test_sent"))
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "test_header"))
        await query.message.answer(d.message_text)


@router.callback_query(Dlv.filter(F.act == "edit"))
async def edit_start(query: CallbackQuery, callback_data: Dlv, ctx: AppContext, lang: str, state: FSMContext) -> None:
    d = ctx.deliveries.get(callback_data.id)
    if d is None or d.status.value not in ("pending", "awaiting_approval", "approved", "deferred"):
        await query.answer(t(lang, "err_state_changed"), show_alert=True)
        return
    await query.answer()
    await state.set_state(EditDelivery.text)
    await state.update_data(delivery_id=d.id)
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "edit_text_prompt"), reply_markup=cancel_keyboard(lang))


@router.message(StateFilter(EditDelivery.text), F.text)
async def edit_receive(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    text = message.text or ""
    if not 20 <= len(text) <= 3500:
        await message.answer(t(lang, "edit_text_length"))
        return
    data = await state.get_data()
    await state.clear()
    assert message.from_user is not None
    ok = ctx.delivery.set_manual_text(int(data["delivery_id"]), manual_text_to_html(text), message.from_user.id)
    await message.answer(t(lang, "edit_text_saved" if ok else "err_state_changed"), reply_markup=menu_for(lang, role))
    d = ctx.deliveries.get(int(data["delivery_id"]))
    if ok and d is not None:
        await message.answer(
            delivery_card(ctx, d, ctx.employees.get(d.employee_id), lang), reply_markup=delivery_buttons(ctx, d, lang)
        )


# ---- confirmations for consequential actions ---------------------------------------
_ASK = {
    "ask_send": ("send", "confirm_send_now"),
    "ask_cancel": ("cancel", "confirm_cancel_delivery"),
    "ask_mark": ("mark", "confirm_mark_sent"),
    "ask_retry": ("retry", "confirm_retry"),
}


@router.callback_query(Dlv.filter(F.act.in_(set(_ASK))))
async def ask(query: CallbackQuery, callback_data: Dlv, lang: str) -> None:
    act, text_key = _ASK[callback_data.act]
    await query.answer()
    await show(
        query,
        t(lang, text_key),
        yes_no(
            lang,
            Cfm(act=f"d_{act}", id=callback_data.id, ts=now_minutes()).pack(),
            Dlv(act="view", id=callback_data.id).pack(),
        ),
    )


@router.callback_query(Cfm.filter(F.act.in_({"d_send", "d_cancel", "d_mark", "d_retry"})))
async def confirmed(query: CallbackQuery, callback_data: Cfm, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    await query.answer()
    admin_id = query.from_user.id
    note: str
    if callback_data.act == "d_send":
        result = await ctx.delivery.send_now(callback_data.id, admin_id)
        note = t(lang, f"result_{result.outcome}", _default=t(lang, "done"))
        if result.reason:
            note += " " + t(lang, f"reason_{result.reason}", _default="")
    elif callback_data.act == "d_cancel":
        note = t(lang, "done" if ctx.delivery.cancel(callback_data.id, admin_id) else "err_state_changed")
    elif callback_data.act == "d_mark":
        note = t(lang, "done" if ctx.delivery.mark_sent(callback_data.id, admin_id) else "err_state_changed")
    else:
        ok = ctx.delivery.allow_retry(callback_data.id, admin_id)
        note = t(lang, "retry_allowed" if ok else "err_state_changed")
    await _render(query, ctx, callback_data.id, lang, note)


# ---- history --------------------------------------------------------------------
@router.message(F.text.in_(labels("menu_history")))
@router.callback_query(Nav.filter(F.to == "history"))
async def history(
    event: Message | CallbackQuery,
    ctx: AppContext,
    lang: str,
    role: Role,
    state: FSMContext,
    callback_data: Nav | None = None,
) -> None:
    await state.clear()
    page = callback_data.page if callback_data else 0
    problems = bool(callback_data and callback_data.arg == "problems")
    items, total = ctx.deliveries.recent(page * PAGE_SIZE, PAGE_SIZE, problems_only=problems)
    lines = [t(lang, "history_problems_title" if problems else "history_title")]
    b = InlineKeyboardBuilder()
    if not items:
        lines.append(t(lang, "history_empty"))
    for d in items:
        emp = ctx.employees.get(d.employee_id)
        name = emp.full_name if emp else "?"
        day = f"{d.occasion_date[8:10]}.{d.occasion_date[5:7]}.{d.occasion_date[:4]}"
        lines.append(f"{day} — {html.escape(name)} — {status_label(lang, d.status.value)}")
        b.button(text=f"{day} {name[:34]}", callback_data=Dlv(act="view", id=d.id))
    b.adjust(1)
    pager(b, lang, "history", "problems" if problems else "", page, total)
    b.row(
        back_button(lang, "history", "" if problems else "problems").model_copy(
            update={"text": t(lang, "btn_all" if problems else "btn_problems_only")}
        ),
        back_button(lang, "imports").model_copy(update={"text": t(lang, "btn_import_history")}),
    )
    if role == Role.OWNER:
        b.row(back_button(lang, "audit").model_copy(update={"text": t(lang, "btn_audit_log")}))
    await answer_cb(event)
    await show(event, "\n".join(lines)[:4000], b.as_markup())


@router.callback_query(Nav.filter(F.to == "imports"))
async def import_history(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    lines = [t(lang, "imports_title")]
    rows = ctx.batches.recent(10)
    if not rows:
        lines.append(t(lang, "history_empty"))
    import json

    for r in rows:
        stats = json.loads(r["stats_json"] or "{}")
        lines.append(
            t(
                lang,
                "imports_row",
                date=r["created_at"][:16].replace("T", " "),
                file=html.escape(r["file_name"]),
                status=t(lang, f"imp_st_{r['status']}"),
                new=stats.get("new", 0),
                changed=stats.get("date_changes", 0),
                errors=stats.get("errors", 0),
            )
        )
    b = InlineKeyboardBuilder()
    b.row(back_button(lang, "history"))
    await query.answer()
    await show(query, "\n".join(lines)[:4000], b.as_markup())


@router.callback_query(Nav.filter(F.to == "audit"))
async def audit_log(query: CallbackQuery, ctx: AppContext, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    lines = [t(lang, "audit_title")]
    for r in ctx.audit.recent(25):
        lines.append(
            f"{r['at'][:16].replace('T', ' ')} · {r['actor_id'] or 'system'} · "
            f"{html.escape(r['action'])} {html.escape(r['target'] or '')}"
        )
    b = InlineKeyboardBuilder()
    b.row(back_button(lang, "history"))
    await query.answer()
    await show(query, "\n".join(lines)[:4000], b.as_markup())
