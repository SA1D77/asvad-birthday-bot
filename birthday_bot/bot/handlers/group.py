"""Corporate group events: binding the group, supergroup migration, the bot's own status.

The bot only publishes congratulations in the group. It does not track or check employees'
membership (v2.1.0): the HR spreadsheet is the single source of who is congratulated.
"""

from __future__ import annotations

import html
import logging

from aiogram import F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command
from aiogram.types import ChatMemberUpdated, Message

from ...context import AppContext
from ...i18n import t
from ...models import Role

LOG = logging.getLogger(__name__)
router = Router(name="group")
router.message.filter(F.chat.type.in_({"group", "supergroup"}))


def _is_configured_group(ctx: AppContext, chat_id: int) -> bool:
    return ctx.settings.group_chat_id == chat_id


@router.message(Command("setgroup"))
async def set_group(message: Message, ctx: AppContext, role: Role, lang: str) -> None:
    if role != Role.OWNER or message.from_user is None:
        return  # silently ignore: do not reveal anything in the group
    chat = message.chat
    ctx.settings.set("group_chat_id", str(chat.id), message.from_user.id)
    ctx.settings.set("group_title", (chat.title or "")[:255], message.from_user.id)
    ctx.audit.log(message.from_user.id, "group_set", f"chat:{chat.id}")
    await message.reply(t(lang, "group_bound_short"))
    # Diagnose right away so the owner learns about missing rights now, not on someone's birthday.
    check = await ctx.gateway.check_group(chat.id)
    hint = "" if check.ok else "\n\n" + t(lang, f"group_problem_{check.problem}")
    await ctx.notifier.notify(
        f"group_set:{chat.id}",
        "group_bound_private",
        owners_only=True,
        min_interval=0,
        title=html.escape(chat.title or str(chat.id)),
        hint=hint,
    )


@router.message(F.migrate_to_chat_id)
async def migrated(message: Message, ctx: AppContext) -> None:
    if _is_configured_group(ctx, message.chat.id) and message.migrate_to_chat_id:
        ctx.settings.set("group_chat_id", str(message.migrate_to_chat_id))
        ctx.audit.log(None, "group_migrated", f"chat:{message.migrate_to_chat_id}")
        LOG.info("Configured group migrated to a supergroup")


@router.my_chat_member()
async def bot_status_changed(event: ChatMemberUpdated, ctx: AppContext) -> None:
    if not _is_configured_group(ctx, event.chat.id):
        return
    status = event.new_chat_member.status
    if status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
        await ctx.notifier.notify("bot_removed", "notify_bot_removed", owners_only=True, min_interval=0)
    elif status == ChatMemberStatus.RESTRICTED and not getattr(event.new_chat_member, "can_send_messages", True):
        await ctx.notifier.notify("bot_restricted", "notify_bot_restricted", owners_only=True, min_interval=0)
