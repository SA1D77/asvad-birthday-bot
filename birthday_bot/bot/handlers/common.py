"""Entry points available to everyone in a private chat: /start, help, language,
employee self-registration and own status. Everything else is admin-only."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...context import AppContext
from ...i18n import t
from ...models import Role
from ...services.linking import LinkError
from ..callbacks import Lang, Nav
from ..states import Registration
from ..ui import labels, menu_for

router = Router(name="common")
router.message.filter(F.chat.type == "private")


def _welcome(ctx: AppContext, role: Role, lang: str) -> str:
    if role.is_admin:
        return t(lang, "welcome_admin", company=html.escape(ctx.config.company_name))
    return t(lang, "welcome_employee", company=html.escape(ctx.config.company_name))


@router.message(CommandStart(deep_link=True))
async def start_deep_link(
    message: Message, command: CommandObject, ctx: AppContext, role: Role, lang: str, state: FSMContext
) -> None:
    await state.clear()
    payload = command.args or ""
    if payload.startswith("reg_") and message.from_user:
        await _redeem(message, ctx, payload[4:], lang)
        return
    await message.answer(_welcome(ctx, role, lang), reply_markup=menu_for(lang, role))


@router.message(CommandStart())
@router.message(Command("menu"))
async def start(message: Message, ctx: AppContext, role: Role, lang: str, state: FSMContext) -> None:
    await state.clear()
    await message.answer(_welcome(ctx, role, lang), reply_markup=menu_for(lang, role))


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


# ---- employee self-service -------------------------------------------------
@router.message(F.text.in_(labels("emp_register")))
@router.message(Command("register"))
async def ask_code(message: Message, ctx: AppContext, lang: str, state: FSMContext) -> None:
    if message.from_user and ctx.links.by_user(message.from_user.id) is not None:
        await message.answer(t(lang, "reg_already"))
        return
    await state.set_state(Registration.code)
    await message.answer(t(lang, "reg_ask_code"))


@router.message(StateFilter(Registration.code), F.text)
async def receive_code(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    await state.clear()
    await _redeem(message, ctx, message.text or "", lang)


async def _redeem(message: Message, ctx: AppContext, code: str, lang: str) -> None:
    assert message.from_user is not None
    try:
        result = await ctx.linking.redeem(message.from_user.id, code)
    except LinkError as exc:
        await message.answer(t(lang, f"reg_err_{exc.code}", _default=t(lang, "reg_err_code_invalid")))
        return
    ctx.delivery.reschedule_now(result.employee_id)
    role = ctx.role(message.from_user.id)
    text = t(lang, "reg_success", name=html.escape(result.full_name))
    if result.membership is not None and result.membership.status.value == "not_member":
        text += "\n\n" + t(lang, "reg_not_in_group")
    await message.answer(text, reply_markup=menu_for(lang, role))


@router.message(F.text.in_(labels("emp_status")))
@router.message(Command("status"))
async def my_status(message: Message, ctx: AppContext, lang: str, role: Role) -> None:
    if role.is_admin and (message.text or "").startswith("/status"):
        from .status import send_status  # admins get the system status

        await send_status(message, ctx, lang)
        return
    assert message.from_user is not None
    link = ctx.links.by_user(message.from_user.id)
    if link is None:
        await message.answer(t(lang, "my_status_unlinked"))
        return
    emp = ctx.employees.get(int(link["employee_id"]))
    if emp is None:
        await message.answer(t(lang, "my_status_unlinked"))
        return
    member = t(lang, f"membership_{link['membership_status']}")
    await message.answer(
        t(lang, "my_status_linked", name=html.escape(emp.full_name), date=emp.birthday_label, member=member)
    )


@router.message(Command("help"))
@router.message(F.text.in_(labels("menu_help")))
async def help_(message: Message, lang: str, role: Role) -> None:
    await message.answer(t(lang, "help_admin" if role.is_admin else "help_employee"), reply_markup=menu_for(lang, role))


@router.callback_query(Nav.filter(F.to == "noop"))
async def noop(query: CallbackQuery) -> None:
    await query.answer()
