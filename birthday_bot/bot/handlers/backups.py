"""Backup management (owners only)."""

from __future__ import annotations

import asyncio
import html

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...clock import iso
from ...context import AppContext
from ...i18n import t
from ...migrations import migrate
from ...services.backup import BackupError
from ..callbacks import Bk, Cfm, is_fresh, now_minutes
from ..middlewares import IsOwner
from ..ui import answer_cb, back_button, labels, show, yes_no

router = Router(name="backups")
router.message.filter(F.chat.type == "private", IsOwner)
router.callback_query.filter(IsOwner)


def _token(name: str) -> str:
    return name.removeprefix("birthday-").removesuffix(".sqlite3")


def _name(token: str) -> str:
    return f"birthday-{token}.sqlite3"


@router.message(F.text.in_(labels("menu_backups")))
@router.callback_query(Bk.filter(F.act == "home"))
async def backups_menu(event: Message | CallbackQuery, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await state.clear()
    items = ctx.backups.list()[:10]
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_backup_create"), callback_data=Bk(act="create"))
    for info in items:
        b.button(
            text=f"{info.created:%d.%m.%Y %H:%M} · {t(lang, f'bk_reason_{info.reason}', _default=info.reason)}"
            f" · {info.size // 1024} KB",
            callback_data=Bk(act="view", name=_token(info.name)),
        )
    b.adjust(1)
    text = t(
        lang,
        "backups_title",
        dir=html.escape(str(ctx.config.backup_dir)),
        n=len(ctx.backups.list()),
        retention=ctx.settings.get("backup_retention_days"),
    )
    await answer_cb(event)
    await show(event, text, b.as_markup())


@router.callback_query(Bk.filter(F.act == "create"))
async def create(query: CallbackQuery, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await query.answer(t(lang, "backup_creating"))
    try:
        info = await asyncio.to_thread(ctx.backups.create, "manual")
    except BackupError as exc:
        await show(query, t(lang, f"err_{exc.code}", _default=t(lang, "err_generic")))
        return
    ctx.settings.set("last_backup_at", iso(ctx.clock.now()))
    ctx.settings.set("last_backup_file", info.name)
    ctx.audit.log(query.from_user.id, "backup_create", info.name)
    await backups_menu(query, ctx, lang, state)


@router.callback_query(Bk.filter(F.act == "view"))
async def view(query: CallbackQuery, callback_data: Bk, ctx: AppContext, lang: str) -> None:
    try:
        info = ctx.backups.get(_name(callback_data.name))
    except BackupError:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    await query.answer(t(lang, "backup_verifying"))
    ok = await asyncio.to_thread(ctx.backups.checksum_ok, info)
    b = InlineKeyboardBuilder()
    if ok:
        b.button(text=t(lang, "btn_backup_restore"), callback_data=Bk(act="ask_restore", name=callback_data.name))
        b.button(text=t(lang, "btn_backup_download"), callback_data=Bk(act="ask_dl", name=callback_data.name))
    b.adjust(1)
    b.row(back_button(lang).model_copy(update={"callback_data": Bk(act="home").pack()}))
    await show(
        query,
        t(
            lang,
            "backup_info",
            name=html.escape(info.name),
            date=f"{info.created:%d.%m.%Y %H:%M}",
            size=info.size // 1024,
            verified=t(lang, "backup_ok" if ok else "backup_bad"),
        ),
        b.as_markup(),
    )


@router.callback_query(Bk.filter(F.act.in_({"ask_restore", "ask_dl"})))
async def ask(query: CallbackQuery, callback_data: Bk, lang: str) -> None:
    restore = callback_data.act == "ask_restore"
    await query.answer()
    await show(
        query,
        t(lang, "confirm_restore" if restore else "confirm_download"),
        yes_no(
            lang,
            Cfm(act="bk_restore" if restore else "bk_dl", arg=callback_data.name, ts=now_minutes()).pack(),
            Bk(act="home").pack(),
        ),
    )


@router.callback_query(Cfm.filter(F.act == "bk_dl"))
async def download(query: CallbackQuery, callback_data: Cfm, bot: Bot, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    try:
        info = ctx.backups.get(_name(callback_data.arg))
    except BackupError:
        await query.answer(t(lang, "err_not_found"), show_alert=True)
        return
    await query.answer()
    ctx.audit.log(query.from_user.id, "backup_download", info.name)
    await bot.send_document(
        query.from_user.id,
        FSInputFile(info.path, filename=info.name),
        caption=t(lang, "backup_download_caption"),
        protect_content=True,
    )


@router.callback_query(Cfm.filter(F.act == "bk_restore"))
async def restore(query: CallbackQuery, callback_data: Cfm, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    await query.answer(t(lang, "backup_restoring"))
    name = _name(callback_data.arg)
    # Hold the delivery lock so no congratulation is processed during the swap.
    async with ctx.delivery.lock:
        try:
            info = ctx.backups.restore(name)
            migrate(ctx.db)  # an older backup may need schema upgrades
            ctx.employees.bump_revision()  # invalidates import previews built on the old data
        except BackupError as exc:
            await show(query, t(lang, f"err_{exc.code}", _default=t(lang, "err_generic")))
            return
    ctx.audit.log(query.from_user.id, "backup_restore", info.name)
    await show(query, t(lang, "backup_restored", name=html.escape(info.name)))
