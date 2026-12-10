"""Entry points in a private chat: /start, /menu, /cancel, /help, language.

Since v2.1.0 the bot has no employee-facing features: employees never register or link a
Telegram account. Anyone who is not an owner or administrator only sees a short notice with
their own Telegram ID (so an owner can add them as an administrator). Everything else is
admin-only.
"""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...context import AppContext
from ...i18n import t
from ...models import Role
from ..callbacks import Lang, Nav
from ..ui import labels, menu_for

router = Router(name="common")
router.message.filter(F.chat.type == "private")


def _welcome(ctx: AppContext, role: Role, lang: str, user_id: int) -> str:
    if role.is_admin:
        return t(lang, "welcome_admin", company=html.escape(ctx.config.company_name))
    return t(lang, "welcome_guest", company=html.escape(ctx.config.company_name), user_id=user_id)


@router.message(CommandStart())
@router.message(Command("menu"))
async def start(message: Message, ctx: AppContext, role: Role, lang: str, state: FSMContext) -> None:
    # Deep-link payloads (old v2.0 registration links) are ignored: /start always shows the welcome.
    await state.clear()
    user_id = message.from_user.id if message.from_user else 0
    await message.answer(_welcome(ctx, role, lang, user_id), reply_markup=menu_for(lang, role))


@router.message(Command("cancel"))
@router.message(F.text.in_(labels("btn_cancel")))
async def cancel(message: Message, role: Role, lang: str, state: FSMContext) -> None:
    await state.clear()
    await message.answer(t(lang, "cancelled"), reply_markup=menu_for(lang, role))


@router.message(F.text.in_(labels("menu_language")))
@router.message(Command("language"))
async def language_menu(message: Message, lang: str) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🇷🇺 Русский", callback_data=Lang(code="ru").pack()),
                InlineKeyboardButton(text="🇺🇿 Oʻzbekcha", callback_data=Lang(code="uz").pack()),
            ]
        ]
    )
    await message.answer(t(lang, "choose_language"), reply_markup=kb)


@router.callback_query(Lang.filter())
async def set_language(query: CallbackQuery, callback_data: Lang, ctx: AppContext, role: Role) -> None:
    if callback_data.code not in ("ru", "uz"):
        await query.answer()
        return
    ctx.prefs.set_language(query.from_user.id, callback_data.code)
    lang = callback_data.code
    await query.answer(t(lang, "language_set"))
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "language_set"), reply_markup=menu_for(lang, role))


@router.message(Command("status"))
async def status_command(message: Message, ctx: AppContext, lang: str, role: Role) -> None:
    if not role.is_admin:
        await message.answer(t(lang, "access_denied"), reply_markup=menu_for(lang, role))
        return
    from .status import send_status

    await send_status(message, ctx, lang)


@router.message(Command("help"))
@router.message(F.text.in_(labels("menu_help")))
async def help_(message: Message, lang: str, role: Role) -> None:
    await message.answer(t(lang, "help_admin" if role.is_admin else "help_guest"), reply_markup=menu_for(lang, role))


@router.callback_query(Nav.filter(F.to == "noop"))
async def noop(query: CallbackQuery) -> None:
    await query.answer()
