"""Settings -> Database management (owners only): clear the employee database.

Two explicit confirmations, each carrying a single-use token and a timestamp, so a stale
or forwarded button can never start a reset. The work itself is in
``services.employee_reset`` (backup -> verify -> one transaction).
"""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...context import AppContext
from ...i18n import t
from ...services.employee_reset import ResetError
from ..callbacks import Bk, Dbm, Set, is_fresh, now_minutes
from ..middlewares import IsOwner
from ..telegram_safety import report_after_commit
from ..ui import answer_cb, show

router = Router(name="database")
router.callback_query.filter(IsOwner)  # administrators fall through to the deny-all fallback

RESET_CONFIRM_MINUTES = 10


def _summary_text(ctx: AppContext, lang: str) -> str:
    s = ctx.reset.summary()
    return t(
        lang,
        "db_summary",
        employees=s.employees,
        active=s.active,
        inactive=s.inactive,
        deliveries=s.deliveries,
        pending=s.pending_deliveries,
        batches=s.import_batches,
        auto=t(lang, "on" if ctx.settings.get_bool("auto_enabled") else "off"),
    )


@router.callback_query(Dbm.filter(F.act.in_({"home", "state"})))
async def database_menu(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    ctx.reset.revoke_token(query.from_user.id)
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_db_clear"), callback_data=Dbm(act="ask1"))
    b.button(text=t(lang, "btn_db_state"), callback_data=Dbm(act="state"))
    b.button(text=t(lang, "btn_db_backups"), callback_data=Bk(act="home"))
    b.button(text=t(lang, "btn_back"), callback_data=Set(act="home"))
    b.adjust(1)
    await answer_cb(query)
    await show(query, t(lang, "db_title") + "\n\n" + _summary_text(ctx, lang), b.as_markup())


@router.callback_query(Dbm.filter(F.act == "ask1"))
async def ask_first(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    token = ctx.reset.issue_token(query.from_user.id, step=1)
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_db_clear_continue"), callback_data=Dbm(act="ask2", tok=token, ts=now_minutes()))
    b.button(text=t(lang, "btn_cancel"), callback_data=Dbm(act="cancel"))
    b.adjust(1)
    await answer_cb(query)
    await show(query, t(lang, "db_clear_warning") + "\n\n" + _summary_text(ctx, lang), b.as_markup())


@router.callback_query(Dbm.filter(F.act == "ask2"))
async def ask_second(query: CallbackQuery, callback_data: Dbm, ctx: AppContext, lang: str) -> None:
    user_id = query.from_user.id
    if not is_fresh(callback_data.ts, RESET_CONFIRM_MINUTES) or not ctx.reset.token_valid(
        user_id, callback_data.tok, step=1
    ):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    token = ctx.reset.issue_token(user_id, step=2)  # the first-step button is now dead
    s = ctx.reset.summary()
    b = InlineKeyboardBuilder()
    b.button(
        text=t(lang, "btn_db_clear_final", n=s.employees), callback_data=Dbm(act="run", tok=token, ts=now_minutes())
    )
    b.button(text=t(lang, "btn_cancel"), callback_data=Dbm(act="cancel"))
    b.adjust(1)
    await answer_cb(query)
    await show(query, t(lang, "db_clear_final", employees=s.employees, deliveries=s.deliveries), b.as_markup())


@router.callback_query(Dbm.filter(F.act == "run"))
async def run_reset(query: CallbackQuery, callback_data: Dbm, ctx: AppContext, lang: str) -> None:
    user_id = query.from_user.id
    if not is_fresh(callback_data.ts, RESET_CONFIRM_MINUTES) or not ctx.reset.token_valid(
        user_id, callback_data.tok, step=2
    ):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    await answer_cb(query, t(lang, "db_clearing"))
    try:
        outcome = await ctx.reset.reset(user_id, callback_data.tok)
    except ResetError as exc:
        await show(query, t(lang, f"err_{exc.code}", _default=t(lang, "err_generic")))
        return
    s = outcome.summary
    now = ctx.reset.summary()
    # Committed. A Telegram failure while reporting it must never look like a failed reset, and the
    # single-use token is already spent, so a repeated press cannot clear newly imported data.
    await report_after_commit(
        query,
        lang,
        t(
            lang,
            "db_cleared",
            employees=s.employees,
            deliveries=s.deliveries,
            batches=s.import_batches,
            active=now.active,
            inactive=now.inactive,
            pending=now.pending_deliveries,
            backup=html.escape(outcome.backup_file),
        ),
    )
    await ctx.notifier.notify(
        f"employee_reset:{outcome.backup_file}",
        "notify_employee_reset",
        owners_only=True,
        min_interval=0,
        uid=user_id,
        employees=s.employees,
        backup=html.escape(outcome.backup_file),
    )


@router.callback_query(Dbm.filter(F.act == "cancel"))
async def cancel_reset(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    ctx.reset.revoke_token(query.from_user.id)
    await answer_cb(query)
    await show(query, t(lang, "db_clear_cancelled"))
