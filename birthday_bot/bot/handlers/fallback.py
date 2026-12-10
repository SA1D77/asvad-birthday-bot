"""Last-resort handlers: deny anything not matched by an authorized handler."""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from ...i18n import t
from ...models import Role
from ..ui import menu_for

LOG = logging.getLogger(__name__)
router = Router(name="fallback")


@router.callback_query()
async def unknown_callback(query: CallbackQuery, role: Role, lang: str) -> None:
    # Reached for forged/outdated callbacks or insufficient permissions. No action is taken.
    if not role.is_admin:
        LOG.warning("Denied callback from a non-admin user")
    await query.answer(t(lang, "access_denied" if not role.is_admin else "err_expired"), show_alert=True)


@router.message(F.chat.type == "private")
async def unknown_message(message: Message, role: Role, lang: str) -> None:
    key = "unknown_admin" if role.is_admin else "unknown_employee"
    await message.answer(t(lang, key), reply_markup=menu_for(lang, role))
