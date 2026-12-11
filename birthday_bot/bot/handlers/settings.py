"""Settings, administrators (owner), birthday images and group configuration."""

from __future__ import annotations

import html
from datetime import datetime

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...clock import parse_iso
from ...context import AppContext
from ...i18n import t
from ...models import Role
from ...services.telegram_gateway import AmbiguousDeliveryError, NotDeliveredError
from ..callbacks import Cfm, Dbm, Gm, Grp, Lang, Ntf, Set, is_fresh, now_minutes
from ..middlewares import IsAdmin
from ..readiness import auto_enable_problems
from ..states import AddAdmin, AddImage, SettingInput
from ..ui import (
    answer_cb,
    back_button,
    cancel_keyboard,
    labels,
    menu_for,
    pick_user_keyboard,
    plain_excerpt,
    show,
    yes_no,
)

router = Router(name="settings")
router.message.filter(F.chat.type == "private", IsAdmin)
router.callback_query.filter(IsAdmin)

TOGGLES = ("auto_enabled", "approval_mode", "images_enabled")
CHOICES: dict[str, tuple[str, ...]] = {
    "message_language": ("ru", "uz", "ru_uz"),
    "feb29_policy": ("feb28", "mar1", "skip"),
    "recovery_window_hours": ("2", "4", "6", "8", "12"),
    "backup_retention_days": ("7", "14", "30", "60", "90"),
}
INPUTS = ("send_time", "signature_ru", "signature_uz", "backup_time")


def _value_label(lang: str, key: str, value: str) -> str:
    if key in TOGGLES:
        return t(lang, "on" if value == "1" else "off")
    return t(lang, f"opt_{key}_{value}", _default=value or "—")


def _allowed(ctx: AppContext, role: Role, key: str) -> bool:
    spec = ctx.settings.specs.get(key)
    return spec is not None and (not spec.owner_only or role == Role.OWNER)


@router.message(F.text.in_(labels("menu_settings")))
@router.callback_query(Set.filter(F.act == "home"))
async def settings_menu(
    event: Message | CallbackQuery, ctx: AppContext, lang: str, role: Role, state: FSMContext
) -> None:
    await state.clear()
    s = ctx.settings
    b = InlineKeyboardBuilder()
    for key in (
        "auto_enabled",
        "send_time",
        "approval_mode",
        "message_language",
        "feb29_policy",
        "recovery_window_hours",
    ):
        label = t(lang, f"set_{key}", value=_value_label(lang, key, s.get(key)))
        act = "toggle" if key in TOGGLES else "input" if key in INPUTS else "choose"
        b.button(text=label, callback_data=Set(act=act, val=key))
    b.button(text=t(lang, "set_signature"), callback_data=Set(act="signature"))
    b.button(
        text=t(lang, "set_images", value=_value_label(lang, "images_enabled", s.get("images_enabled"))),
        callback_data=Set(act="images"),
    )
    b.button(text=t(lang, "set_ui_language"), callback_data=Set(act="ui_lang"))
    if role == Role.OWNER:
        b.button(text=t(lang, "set_admins"), callback_data=Set(act="admins"))
        b.button(text=t(lang, "set_group"), callback_data=Set(act="group"))
        b.button(text=t(lang, "set_gemini"), callback_data=Gm(act="home"))
        b.button(text=t(lang, "set_database"), callback_data=Dbm(act="home"))
        b.button(
            text=t(lang, "set_backup_retention_days", value=s.get("backup_retention_days")),
            callback_data=Set(act="choose", val="backup_retention_days"),
        )
        b.button(
            text=t(lang, "set_backup_time", value=s.get("backup_time")),
            callback_data=Set(act="input", val="backup_time"),
        )
    b.adjust(1)
    await answer_cb(event)
    await show(event, t(lang, "settings_title", tz=ctx.config.timezone_name), b.as_markup())


def _settings_back(lang: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(back_button(lang).model_copy(update={"callback_data": Set(act="home").pack()}))
    return b.as_markup()


@router.callback_query(Set.filter(F.act == "toggle"))
async def toggle(
    query: CallbackQuery, callback_data: Set, ctx: AppContext, lang: str, role: Role, state: FSMContext
) -> None:
    key = callback_data.val
    if key not in TOGGLES or not _allowed(ctx, role, key):
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    new = "0" if ctx.settings.get_bool(key) else "1"
    if key == "auto_enabled" and new == "1":
        # Validate before publishing anything automatically (Gemini is optional: templates exist).
        blocking, warnings = await auto_enable_problems(ctx)
        if blocking:
            await answer_cb(query)
            text = t(lang, "auto_blocked") + "\n\n" + "\n".join("• " + t(lang, k) for k in blocking)
            await show(query, text, _settings_back(lang))
            return
        if warnings:
            with ctx.db.transaction():
                ctx.settings.set(key, new, query.from_user.id)
                ctx.audit.log(query.from_user.id, "setting_change", key, value=new)
            await answer_cb(query, t(lang, "saved"))
            text = t(lang, "auto_enabled_with_warnings") + "\n\n" + "\n".join("• " + t(lang, k) for k in warnings)
            await show(query, text, _settings_back(lang))
            return
    if key == "images_enabled" and new == "1" and not ctx.images.active():
        await query.answer(t(lang, "images_none"), show_alert=True)
        return
    with ctx.db.transaction():
        ctx.settings.set(key, new, query.from_user.id)
        ctx.audit.log(query.from_user.id, "setting_change", key, value=new)
    await query.answer(t(lang, "saved"))
    await settings_menu(query, ctx, lang, role, state)


@router.callback_query(Set.filter(F.act == "choose"))
async def choose(query: CallbackQuery, callback_data: Set, ctx: AppContext, lang: str, role: Role) -> None:
    key = callback_data.val
    if key not in CHOICES or not _allowed(ctx, role, key):
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    b = InlineKeyboardBuilder()
    current = ctx.settings.get(key)
    for value in CHOICES[key]:
        mark = "• " if value == current else ""
        b.button(text=mark + _value_label(lang, key, value), callback_data=Set(act="put", val=f"{key}={value}"))
    b.adjust(1)
    b.row(back_button(lang).model_copy(update={"callback_data": Set(act="home").pack()}))
    await query.answer()
    await show(query, t(lang, f"help_{key}", _default=t(lang, "choose_value")), b.as_markup())


@router.callback_query(Set.filter(F.act == "put"))
async def put(
    query: CallbackQuery, callback_data: Set, ctx: AppContext, lang: str, role: Role, state: FSMContext
) -> None:
    key, _, value = callback_data.val.partition("=")
    if key not in CHOICES or value not in CHOICES[key] or not _allowed(ctx, role, key):
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    with ctx.db.transaction():
        ctx.settings.set(key, value, query.from_user.id)
        ctx.audit.log(query.from_user.id, "setting_change", key, value=value)
    await query.answer(t(lang, "saved"))
    await settings_menu(query, ctx, lang, role, state)


@router.callback_query(Set.filter(F.act == "input"))
async def input_start(
    query: CallbackQuery, callback_data: Set, ctx: AppContext, lang: str, role: Role, state: FSMContext
) -> None:
    key = callback_data.val
    if key not in INPUTS or not _allowed(ctx, role, key):
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    await state.set_state(SettingInput.value)
    await state.update_data(key=key)
    await query.answer()
    if isinstance(query.message, Message):
        await query.message.answer(
            t(lang, f"input_{key}", current=html.escape(ctx.settings.get(key) or "—")),
            reply_markup=cancel_keyboard(lang),
        )


@router.message(StateFilter(SettingInput.value), F.text)
async def input_receive(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    data = await state.get_data()
    key = str(data.get("key"))
    if key not in INPUTS or not _allowed(ctx, role, key):
        await state.clear()
        return
    value = (message.text or "").strip()
    if key.startswith("signature_"):
        value = value.replace("\r", "")
    assert message.from_user is not None
    try:
        with ctx.db.transaction():
            ctx.settings.set(key, value, message.from_user.id)
            ctx.audit.log(message.from_user.id, "setting_change", key)
    except ValueError:
        await message.answer(t(lang, f"invalid_{key}", _default=t(lang, "invalid_value")))
        return
    await state.clear()
    await message.answer(t(lang, "saved"), reply_markup=menu_for(lang, role))


@router.callback_query(Set.filter(F.act == "signature"))
async def signature_menu(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    ru = ctx.settings.get("signature_ru") or t(lang, "signature_default")
    uz = ctx.settings.get("signature_uz") or t(lang, "signature_default")
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_edit_signature_ru"), callback_data=Set(act="input", val="signature_ru"))
    b.button(text=t(lang, "btn_edit_signature_uz"), callback_data=Set(act="input", val="signature_uz"))
    b.button(text=t(lang, "btn_reset_signatures"), callback_data=Set(act="sig_reset"))
    b.adjust(1)
    b.row(back_button(lang).model_copy(update={"callback_data": Set(act="home").pack()}))
    await query.answer()
    await show(
        query,
        t(
            lang,
            "signature_title",
            ru=html.escape(ru),
            uz=html.escape(uz),
            company=html.escape(ctx.config.company_name),
        ),
        b.as_markup(),
    )


@router.callback_query(Set.filter(F.act == "sig_reset"))
async def signature_reset(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    with ctx.db.transaction():
        ctx.settings.set("signature_ru", "", query.from_user.id)
        ctx.settings.set("signature_uz", "", query.from_user.id)
        ctx.audit.log(query.from_user.id, "setting_change", "signature_reset")
    await signature_menu(query, ctx, lang)


@router.callback_query(Set.filter(F.act == "ui_lang"))
async def ui_language(query: CallbackQuery, lang: str) -> None:
    b = InlineKeyboardBuilder()
    b.button(text="🇷🇺 Русский", callback_data=Lang(code="ru"))
    b.button(text="🇺🇿 Oʻzbekcha", callback_data=Lang(code="uz"))
    await query.answer()
    await show(query, t(lang, "choose_language"), b.as_markup())


# ---- images ---------------------------------------------------------------------
@router.callback_query(Set.filter(F.act == "images"))
async def images_menu(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    imgs = ctx.images.active()
    b = InlineKeyboardBuilder()
    b.button(
        text=t(lang, "set_images", value=_value_label(lang, "images_enabled", ctx.settings.get("images_enabled"))),
        callback_data=Set(act="toggle", val="images_enabled"),
    )
    b.button(text=t(lang, "btn_add_image"), callback_data=Set(act="img_add"))
    for i, img in enumerate(imgs, 1):
        b.button(text=t(lang, "btn_remove_image", n=i), callback_data=Set(act="img_rm", val=str(img["id"])))
    b.adjust(1)
    b.row(back_button(lang).model_copy(update={"callback_data": Set(act="home").pack()}))
    await query.answer()
    await show(query, t(lang, "images_title", n=len(imgs)), b.as_markup())


@router.callback_query(Set.filter(F.act == "img_add"))
async def image_add_start(query: CallbackQuery, lang: str, state: FSMContext) -> None:
    await state.set_state(AddImage.photo)
    await query.answer()
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "image_send_prompt"), reply_markup=cancel_keyboard(lang))


@router.message(StateFilter(AddImage.photo), F.photo)
async def image_add(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    photo = (message.photo or [])[-1]
    assert message.from_user is not None
    await state.clear()
    if len(ctx.images.active()) >= 20:
        await message.answer(t(lang, "images_limit"), reply_markup=menu_for(lang, role))
        return
    ctx.images.add(photo.file_id, photo.file_unique_id, message.from_user.id)
    ctx.audit.log(message.from_user.id, "image_add")
    await message.answer(t(lang, "image_added"), reply_markup=menu_for(lang, role))


@router.callback_query(Set.filter(F.act == "img_rm"))
async def image_remove(query: CallbackQuery, callback_data: Set, ctx: AppContext, lang: str) -> None:
    if callback_data.val.isdigit() and ctx.images.deactivate(int(callback_data.val)):
        ctx.audit.log(query.from_user.id, "image_remove", f"image:{callback_data.val}")
        if not ctx.images.active():
            ctx.settings.set("images_enabled", "0", query.from_user.id)
    await images_menu(query, ctx, lang)


# ---- administrators (owner only) -------------------------------------------------
@router.callback_query(Set.filter(F.act == "admins"))
async def admins_menu(query: CallbackQuery, ctx: AppContext, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    rows = ctx.admins.all()
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_add_admin"), callback_data=Set(act="admin_add"))
    lines = [t(lang, "admins_owners_head")]
    for owner_id in sorted(ctx.config.owner_ids):
        lines.append(notify_state_line(ctx, lang, owner_id))
        b.button(text=t(lang, "btn_ntf_test", uid=owner_id), callback_data=Ntf(act="test", uid=owner_id))
    lines.append("")
    lines.append(t(lang, "admins_admins_head", n=len(rows)))
    for r in rows:
        uid = int(r["telegram_user_id"])
        lines.append(notify_state_line(ctx, lang, uid))
        b.button(text=t(lang, "btn_ntf_test", uid=uid), callback_data=Ntf(act="test", uid=uid))
        b.button(
            text=t(lang, "btn_remove_admin", uid=uid),
            callback_data=Set(act="admin_ask_rm", val=str(uid)),
        )
    if not rows:
        lines.append(t(lang, "admins_none"))
    b.adjust(1)
    b.row(back_button(lang).model_copy(update={"callback_data": Set(act="home").pack()}))
    await answer_cb(query)
    text = t(lang, "admins_title2") + "\n\n" + "\n".join(lines) + "\n\n" + t(lang, "admins_hint")
    await show(query, text, b.as_markup())


def notify_state_line(ctx: AppContext, lang: str, user_id: int) -> str:
    state = ctx.notifier.state(user_id)
    head, _, reason = state.partition(":")
    label = t(lang, f"ntf_state_{head}", reason=t(lang, f"ntf_reason_{reason}", _default=reason))
    line = f"• <code>{user_id}</code> — {label}"
    failure = ctx.notifier.last_failure(user_id)
    if failure is not None and head != "ok":
        when = datetime.fromtimestamp(failure[1], ctx.config.tz).strftime("%d.%m %H:%M")
        line += " " + t(lang, "ntf_last_failure", when=when)
    return line


@router.callback_query(Ntf.filter(F.act == "test"))
async def notify_test(query: CallbackQuery, callback_data: Ntf, ctx: AppContext, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    uid = callback_data.uid
    if uid not in ctx.config.owner_ids and not ctx.admins.is_admin(uid):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    result = await ctx.notifier.send_test(uid)
    ctx.audit.log(query.from_user.id, "notify_test", f"user:{uid}", result=result or "ok")
    text = t(lang, "ntf_test_ok", uid=uid) if not result else t(lang, f"ntf_test_fail_{result}", uid=uid)
    await query.answer(plain_excerpt(text, 190), show_alert=True)
    await admins_menu(query, ctx, lang, role)


@router.callback_query(Set.filter(F.act == "admin_add"))
async def admin_add_start(query: CallbackQuery, lang: str, role: Role, state: FSMContext) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    await state.set_state(AddAdmin.user)
    await query.answer()
    if isinstance(query.message, Message):
        await query.message.answer(t(lang, "admin_add_prompt"), reply_markup=pick_user_keyboard(lang, 2))


@router.message(StateFilter(AddAdmin.user), F.users_shared | F.text.regexp(r"^\s*\d{4,15}\s*$"))
async def admin_add(message: Message, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    await state.clear()
    if role != Role.OWNER or message.from_user is None:
        return
    if message.users_shared and message.users_shared.users:
        user_id = message.users_shared.users[0].user_id
    else:
        user_id = int((message.text or "0").strip())
    if user_id in ctx.config.owner_ids:
        await message.answer(t(lang, "admin_is_owner"), reply_markup=menu_for(lang, role))
        return
    with ctx.db.transaction():
        added = ctx.admins.add(user_id, message.from_user.id)
        ctx.audit.log(message.from_user.id, "admin_add", f"user:{user_id}")
    await message.answer(
        t(lang, "admin_added" if added else "admin_exists", uid=user_id), reply_markup=menu_for(lang, role)
    )


@router.callback_query(Set.filter(F.act == "admin_ask_rm"))
async def admin_ask_remove(query: CallbackQuery, callback_data: Set, lang: str, role: Role) -> None:
    if role != Role.OWNER or not callback_data.val.isdigit():
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    await query.answer()
    await show(
        query,
        t(lang, "confirm_remove_admin", uid=callback_data.val),
        yes_no(lang, Cfm(act="admin_rm", id=int(callback_data.val), ts=now_minutes()).pack(), Set(act="admins").pack()),
    )


@router.callback_query(Cfm.filter(F.act == "admin_rm"))
async def admin_remove(query: CallbackQuery, callback_data: Cfm, ctx: AppContext, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    with ctx.db.transaction():
        removed = ctx.admins.remove(callback_data.id)
        ctx.audit.log(query.from_user.id, "admin_remove", f"user:{callback_data.id}")
    await query.answer(t(lang, "done" if removed else "err_state_changed"))
    await admins_menu(query, ctx, lang, role)


# ---- group (owner only) -----------------------------------------------------------
def group_text(ctx: AppContext, lang: str, note: str = "") -> str:
    chat_id = ctx.settings.group_chat_id
    if chat_id is None:
        body = t(lang, "grp_not_set")
    else:
        last = ctx.deliveries.last_sent_at()
        body = t(
            lang,
            "grp_info",
            title=html.escape(ctx.settings.get("group_title") or "—"),
            chat_id=chat_id,
            last=format_iso(ctx, last),
        )
    return (note + "\n\n" if note else "") + body


def format_iso(ctx: AppContext, value: str | None) -> str:
    dt = parse_iso(value)
    return dt.astimezone(ctx.config.tz).strftime("%d.%m.%Y %H:%M") if dt else "—"


def group_markup(ctx: AppContext, lang: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if ctx.settings.group_chat_id is not None:
        b.button(text=t(lang, "btn_group_check"), callback_data=Set(act="group_check"))
        b.button(text=t(lang, "btn_grp_test"), callback_data=Grp(act="ask_test"))
    b.button(text=t(lang, "btn_grp_help"), callback_data=Grp(act="help"))
    b.adjust(1)
    b.row(back_button(lang).model_copy(update={"callback_data": Set(act="home").pack()}))
    return b.as_markup()


@router.callback_query(Set.filter(F.act.in_({"group", "group_check"})))
async def group_info(query: CallbackQuery, callback_data: Set, ctx: AppContext, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    chat_id = ctx.settings.group_chat_id
    note = ""
    if callback_data.act == "group_check" and chat_id is not None:
        check = await ctx.gateway.check_group(chat_id)
        if check.problem == "chat_migrated" and check.new_chat_id is not None:
            ctx.settings.set("group_chat_id", str(check.new_chat_id), query.from_user.id)
            ctx.audit.log(query.from_user.id, "group_migrated", f"chat:{check.new_chat_id}")
            chat_id = check.new_chat_id
            check = await ctx.gateway.check_group(chat_id)
        if check.ok and check.title and check.title != ctx.settings.get("group_title"):
            ctx.settings.set("group_title", check.title[:255], query.from_user.id)
        # A failed check never erases the configured group (it may be a temporary API problem).
        note = t(lang, "group_check_ok") if check.ok else t(lang, f"group_problem_{check.problem}")
    await answer_cb(query)
    await show(query, group_text(ctx, lang, note), group_markup(ctx, lang))


@router.callback_query(Grp.filter(F.act == "help"))
async def group_help(query: CallbackQuery, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    b = InlineKeyboardBuilder()
    b.row(back_button(lang).model_copy(update={"callback_data": Set(act="group").pack()}))
    await answer_cb(query)
    await show(query, t(lang, "grp_help"), b.as_markup())


@router.callback_query(Grp.filter(F.act == "ask_test"))
async def group_ask_test(query: CallbackQuery, ctx: AppContext, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    chat_id = ctx.settings.group_chat_id
    if chat_id is None:
        await query.answer(t(lang, "grp_not_set_short"), show_alert=True)
        return
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_grp_test_send"), callback_data=Grp(act="test", ts=now_minutes()))
    b.button(text=t(lang, "btn_cancel"), callback_data=Set(act="group"))
    b.adjust(1)
    await answer_cb(query)
    title = html.escape(ctx.settings.get("group_title") or str(chat_id))
    await show(query, t(lang, "grp_test_confirm", title=title), b.as_markup())


@router.callback_query(Grp.filter(F.act == "test"))
async def group_test(query: CallbackQuery, callback_data: Grp, ctx: AppContext, lang: str, role: Role) -> None:
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    chat_id = ctx.settings.group_chat_id
    if chat_id is None or not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    group_lang = ctx.settings.get("message_language") or "ru"
    if group_lang not in ("ru", "uz"):
        group_lang = "ru"
    try:
        await ctx.gateway.send_message(chat_id, t(group_lang, "grp_test_message"))
    except NotDeliveredError as exc:
        note = t(lang, "grp_test_failed", reason=t(lang, f"group_reason_{exc.reason}", _default=exc.reason))
    except AmbiguousDeliveryError:
        note = t(lang, "grp_test_uncertain")
    else:
        note = t(lang, "grp_test_sent")
    ctx.audit.log(query.from_user.id, "group_test_message", f"chat:{chat_id}")
    await answer_cb(query)
    await show(query, group_text(ctx, lang, note), group_markup(ctx, lang))


@router.callback_query(Grp.filter(F.act == "replace"))
async def group_replace(query: CallbackQuery, callback_data: Grp, ctx: AppContext, lang: str, role: Role) -> None:
    """Confirmation (in private chat) of /setgroup in a different group than the configured one."""
    if role != Role.OWNER:
        await query.answer(t(lang, "access_denied"), show_alert=True)
        return
    pending = ctx.settings.get("group_pending")
    new_id, _, minute = pending.partition("|")
    if not new_id or str(callback_data.ts) != minute or not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    check = await ctx.gateway.check_group(int(new_id))
    if check.problem and check.problem != "api_unavailable":
        await query.answer(plain_excerpt(t(lang, f"group_problem_{check.problem}"), 190), show_alert=True)
        return
    with ctx.db.transaction():
        old = ctx.settings.group_chat_id
        ctx.settings.set("group_chat_id", new_id, query.from_user.id)
        if check.title:
            ctx.settings.set("group_title", check.title[:255], query.from_user.id)
        ctx.settings.set("group_pending", "", query.from_user.id)
        ctx.audit.log(query.from_user.id, "group_replaced", f"chat:{new_id}", previous=old)
    await answer_cb(query, t(lang, "saved"))
    await show(query, group_text(ctx, lang, t(lang, "grp_replaced")), group_markup(ctx, lang))
