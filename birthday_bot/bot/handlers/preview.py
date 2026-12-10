"""Congratulation previews. Previews never create or modify delivery records."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...context import AppContext
from ...i18n import t
from ..callbacks import Emp, Nav, Pv
from ..middlewares import IsAdmin
from ..ui import answer_cb, labels, show

router = Router(name="preview")
router.message.filter(F.chat.type == "private", IsAdmin)
router.callback_query.filter(IsAdmin)

DEMO_NAMES = {"ru": "Даврон", "uz": "Davron", "ru_uz": "Даврон"}


@router.message(F.text.in_(labels("menu_preview")))
@router.callback_query(Nav.filter(F.to == "preview"))
async def preview_menu(event: Message | CallbackQuery, lang: str, state: FSMContext) -> None:
    await state.clear()
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_preview_demo"), callback_data=Pv(act="demo"))
    b.button(text=t(lang, "btn_preview_today"), callback_data=Nav(to="today"))
    b.button(text=t(lang, "btn_preview_employee"), callback_data=Nav(to="emp_search"))
    b.adjust(1)
    await answer_cb(event)
    await show(event, t(lang, "preview_title"), b.as_markup())


async def _send_preview(query: CallbackQuery, ctx: AppContext, lang: str, name: str, again: Pv) -> None:
    await query.answer(t(lang, "generating"))
    mode = ctx.settings.get("message_language")
    composed = await ctx.composer.compose(name, mode)
    if not isinstance(query.message, Message):
        return
    images = ctx.images.active() if ctx.settings.get_bool("images_enabled") else []
    header = t(lang, "preview_header", source=t(lang, f"source_{composed.source}"))
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_regenerate"), callback_data=again)
    await query.message.answer(header)
    if images and len(composed.html) <= 1024:
        await query.message.answer_photo(images[0]["file_id"], caption=composed.html, reply_markup=b.as_markup())
    else:
        await query.message.answer(composed.html, reply_markup=b.as_markup())


@router.callback_query(Pv.filter(F.act == "demo"))
async def demo(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    name = DEMO_NAMES.get(ctx.settings.get("message_language"), "Даврон")
    await _send_preview(query, ctx, lang, name, Pv(act="demo"))


@router.callback_query(Emp.filter(F.act == "preview"))
@router.callback_query(Pv.filter(F.act == "emp"))
async def for_employee(query: CallbackQuery, callback_data: Emp | Pv, ctx: AppContext, lang: str) -> None:
    emp = ctx.employees.get(callback_data.id)
    if emp is None:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    await _send_preview(query, ctx, lang, emp.greeting_name, Pv(act="emp", id=emp.id))
