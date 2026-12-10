"""Keyboards and shared rendering helpers for the admin interface."""

from __future__ import annotations

import contextlib
import html
import logging
import re

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestUsers,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ..context import AppContext
from ..i18n import LANGUAGES, t
from ..models import Delivery, Employee, Role
from .callbacks import Dlv, Nav

LOG = logging.getLogger(__name__)

PAGE_SIZE = 10
# Telegram allows 4096 characters per text message; keep a margin for the parsed entities.
MESSAGE_LIMIT = 4000

# Telegram error texts meaning "this message cannot be edited" (as opposed to a bad new text).
# A message sent with a reply keyboard (ReplyKeyboardMarkup / ReplyKeyboardRemove) can never be
# edited; messages older than 48 h or already deleted cannot be either.
_NOT_EDITABLE_HINTS = (
    "message can't be edited",
    "message to edit not found",
    "there is no text in the message to edit",
    "message_id_invalid",
)

ADMIN_MENU_KEYS = [
    ("menu_today", "menu_upcoming"),
    ("menu_employees", "menu_import"),
    ("menu_export", "menu_linking"),
    ("menu_preview", "menu_history"),
    ("menu_settings", "menu_status"),
    ("menu_backups", "menu_help"),
]
EMPLOYEE_MENU_KEYS = [("emp_register", "emp_status"), ("menu_language",)]


def all_menu_labels() -> set[str]:
    keys = [k for pair in ADMIN_MENU_KEYS for k in pair] + [k for pair in EMPLOYEE_MENU_KEYS for k in pair]
    return {label for k in [*keys, "btn_cancel"] for label in labels(k)}


def labels(key: str) -> set[str]:
    """All localized labels of a reply-keyboard button (users may switch language)."""
    return {t(lang, key) for lang in LANGUAGES}


def admin_menu(lang: str, role: Role) -> ReplyKeyboardMarkup:
    rows = []
    for pair in ADMIN_MENU_KEYS:
        row = [KeyboardButton(text=t(lang, k)) for k in pair if k != "menu_backups" or role == Role.OWNER]
        rows.append(row)
    return ReplyKeyboardMarkup(
        keyboard=rows, resize_keyboard=True, is_persistent=True, input_field_placeholder=t(lang, "menu_placeholder")
    )


def employee_menu(lang: str) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=t(lang, k)) for k in pair] for pair in EMPLOYEE_MENU_KEYS]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def menu_for(lang: str, role: Role) -> ReplyKeyboardMarkup:
    return admin_menu(lang, role) if role.is_admin else employee_menu(lang)


def cancel_keyboard(lang: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t(lang, "btn_cancel"))]], resize_keyboard=True, one_time_keyboard=True
    )


def pick_user_keyboard(lang: str, request_id: int) -> ReplyKeyboardMarkup:
    button = KeyboardButton(
        text=t(lang, "btn_pick_user"),
        request_users=KeyboardButtonRequestUsers(request_id=request_id, user_is_bot=False, max_quantity=1),
    )
    return ReplyKeyboardMarkup(
        keyboard=[[button], [KeyboardButton(text=t(lang, "btn_cancel"))]], resize_keyboard=True, one_time_keyboard=True
    )


def back_button(lang: str, to: str = "home", arg: str = "", page: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=t(lang, "btn_back"), callback_data=Nav(to=to, arg=arg, page=page).pack())


def pager(
    builder: InlineKeyboardBuilder, lang: str, to: str, arg: str, page: int, total: int, size: int = PAGE_SIZE
) -> None:
    pages = max(1, (total + size - 1) // size)
    if pages <= 1:
        return
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(text="◀️", callback_data=Nav(to=to, arg=arg, page=page - 1).pack()))
    row.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=Nav(to="noop").pack()))
    if page + 1 < pages:
        row.append(InlineKeyboardButton(text="▶️", callback_data=Nav(to=to, arg=arg, page=page + 1).pack()))
    builder.row(*row)


def is_not_editable(exc: TelegramBadRequest) -> bool:
    text = str(exc.message).lower()
    return any(hint in text for hint in _NOT_EDITABLE_HINTS)


async def edit_or_send(msg: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> Message | None:
    """Edit ``msg`` in place; if Telegram says it cannot be edited, send ``text`` as a new message.

    Only use this for messages the bot sent with no keyboard or an *inline* keyboard. Any other
    error (invalid HTML, text too long, …) is a real bug and is re-raised, never hidden.
    Returns the message now showing ``text`` (``None`` if the content was already identical).
    """
    if msg.text is not None:
        try:
            edited = await msg.edit_text(text, reply_markup=markup)
            return edited if isinstance(edited, Message) else msg
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc.message):
                return None
            if not is_not_editable(exc):
                raise
            LOG.info("Message cannot be edited; sending a new one instead")
    return await msg.answer(text, reply_markup=markup)


async def show(event: Message | CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Edit the originating message for callbacks, send a new one for messages.

    Only inline keyboards are allowed: Telegram cannot edit a message into a reply keyboard.
    """
    if isinstance(event, CallbackQuery):
        msg = event.message
        if isinstance(msg, Message):
            await edit_or_send(msg, text, markup)
        return
    await event.answer(text, reply_markup=markup)


def clip_lines(lines: list[str], more: str, limit: int = MESSAGE_LIMIT) -> str:
    """Join HTML lines without exceeding ``limit``, dropping whole lines (never cutting a tag).

    Each element of ``lines`` must be well-formed HTML on its own. ``more`` is appended when
    something was dropped.
    """
    out: list[str] = []
    used = 0
    budget = limit - len(more) - 1
    for line in lines:
        cost = len(line) + (1 if out else 0)
        if used + cost > budget:
            out.append(more)
            break
        out.append(line)
        used += cost
    return "\n".join(out)


def plain_excerpt(html_text: str, limit: int) -> str:
    """Escaped plain-text excerpt of an HTML fragment that fits in ``limit`` characters."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", html_text))
    escaped = html.escape(plain)
    if len(escaped) <= limit:
        return escaped
    parts: list[str] = []
    used = 0
    for ch in plain:  # escape char by char so an entity like &amp; is never split
        piece = html.escape(ch)
        if used + len(piece) > limit - 1:
            break
        parts.append(piece)
        used += len(piece)
    return "".join(parts) + "…"


async def answer_cb(event: Message | CallbackQuery, text: str | None = None, alert: bool = False) -> None:
    if isinstance(event, CallbackQuery):
        with contextlib.suppress(TelegramBadRequest):
            await event.answer(text, show_alert=alert)


def link_icon(e: Employee) -> str:
    if not e.linked:
        return "⚠️"
    return {"member": "✅", "not_member": "🚪"}.get(e.membership_status or "", "❔")


def status_label(lang: str, status: str) -> str:
    return t(lang, f"st_{status}")


def employee_card(ctx: AppContext, e: Employee, lang: str) -> str:
    lines = [
        f"👤 <b>{html.escape(e.full_name)}</b>",
        t(lang, "card_greeting_name", name=html.escape(e.greeting_name)),
        t(lang, "card_birthday", date=e.birthday_label),
        t(lang, "card_active") if e.is_active else t(lang, "card_inactive"),
    ]
    if e.linked:
        member = t(lang, f"membership_{e.membership_status or 'unknown'}")
        lines.append(t(lang, "card_linked", user_id=e.telegram_user_id, member=member))
    else:
        lines.append(t(lang, "card_unlinked"))
    year = ctx.delivery.now_local().year
    d = ctx.deliveries.for_employee_year(e.id, year)
    if d is not None:
        lines.append(t(lang, "card_delivery", year=year, status=status_label(lang, d.status.value)))
    return "\n".join(lines)


def delivery_card(ctx: AppContext, d: Delivery, e: Employee | None, lang: str) -> str:
    name = html.escape(e.full_name) if e else "?"
    day = f"{d.occasion_date[8:10]}.{d.occasion_date[5:7]}.{d.occasion_date[:4]}"
    lines = [
        t(lang, "dlv_title", name=name, date=day),
        t(lang, "dlv_status", status=status_label(lang, d.status.value)),
    ]
    if d.status_reason:
        lines.append(
            t(lang, "dlv_reason", reason=html.escape(t(lang, f"reason_{d.status_reason}", _default=d.status_reason)))
        )
    if d.text_source:
        lines.append(t(lang, "dlv_source", source=t(lang, f"source_{d.text_source}")))
    if d.approved_by:
        lines.append(t(lang, "dlv_approved"))
    head = "\n".join(lines)
    if not d.message_text:
        return head
    header = "\n\n" + t(lang, "dlv_text_header") + "\n\n"
    budget = MESSAGE_LIMIT - len(head) - len(header)
    text = d.message_text
    if len(text) > budget:
        # Never cut the greeting's HTML mid-tag: show an escaped plain-text excerpt instead.
        text = plain_excerpt(text, budget)
    return head + header + text


def delivery_buttons(ctx: AppContext, d: Delivery, lang: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    today = ctx.delivery.now_local().date().isoformat()
    status = d.status.value
    if status in ("pending", "awaiting_approval", "approved", "deferred"):
        b.button(text=t(lang, "btn_regenerate"), callback_data=Dlv(act="regen", id=d.id))
        b.button(text=t(lang, "btn_edit_text"), callback_data=Dlv(act="edit", id=d.id))
        if d.approved_by is None and ctx.settings.get_bool("approval_mode"):
            b.button(text=t(lang, "btn_approve"), callback_data=Dlv(act="approve", id=d.id))
        if d.occasion_date == today:
            b.button(text=t(lang, "btn_send_now"), callback_data=Dlv(act="ask_send", id=d.id))
        b.button(text=t(lang, "btn_test_me"), callback_data=Dlv(act="test", id=d.id))
        b.button(text=t(lang, "btn_cancel_delivery"), callback_data=Dlv(act="ask_cancel", id=d.id))
    elif status == "uncertain":
        b.button(text=t(lang, "btn_mark_sent"), callback_data=Dlv(act="ask_mark", id=d.id))
        if d.occasion_date == today:
            b.button(text=t(lang, "btn_retry"), callback_data=Dlv(act="ask_retry", id=d.id))
    elif status in ("failed", "skipped") and d.occasion_date == today:
        b.button(text=t(lang, "btn_retry"), callback_data=Dlv(act="ask_retry", id=d.id))
    b.adjust(2)
    b.row(back_button(lang, "today"))
    return b.as_markup()


def yes_no(lang: str, yes_cb: str, no_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t(lang, "btn_confirm"), callback_data=yes_cb),
                InlineKeyboardButton(text=t(lang, "btn_cancel"), callback_data=no_cb),
            ]
        ]
    )
