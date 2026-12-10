"""Corporate group events: binding the group, membership tracking, migration.

The Bot API cannot list all members of an existing group. Membership is
therefore tracked from ``chat_member`` updates (bot must be an administrator),
join/leave service messages, and explicit ``getChatMember`` checks right
before each publication.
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
from ...services.telegram_gateway import membership_from_status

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


@router.message(F.new_chat_members)
async def joined(message: Message, ctx: AppContext) -> None:
    if not _is_configured_group(ctx, message.chat.id):
        return
    for user in message.new_chat_members or []:
        employee_id = ctx.linking.on_member_event(user.id, True)
        if employee_id is not None:
            ctx.delivery.reschedule_now(employee_id)


@router.message(F.left_chat_member)
async def left(message: Message, ctx: AppContext) -> None:
    if _is_configured_group(ctx, message.chat.id) and message.left_chat_member:
        ctx.linking.on_member_event(message.left_chat_member.id, False)


@router.chat_member()
async def member_update(event: ChatMemberUpdated, ctx: AppContext) -> None:
    if not _is_configured_group(ctx, event.chat.id):
        return
    new = event.new_chat_member
    is_member = membership_from_status(str(new.status), getattr(new, "is_member", None)).value == "member"
    employee_id = ctx.linking.on_member_event(new.user.id, is_member)
    if employee_id is not None and is_member:
        ctx.delivery.reschedule_now(employee_id)


@router.my_chat_member()
async def bot_status_changed(event: ChatMemberUpdated, ctx: AppContext) -> None:
    if not _is_configured_group(ctx, event.chat.id):
        return
    status = event.new_chat_member.status
    if status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
        await ctx.notifier.notify("bot_removed", "notify_bot_removed", owners_only=True, min_interval=0)
    elif status == ChatMemberStatus.RESTRICTED or (
        status == ChatMemberStatus.MEMBER and event.old_chat_member.status == ChatMemberStatus.ADMINISTRATOR
    ):
        await ctx.notifier.notify("bot_demoted", "group_bot_not_admin", owners_only=True, min_interval=0)
