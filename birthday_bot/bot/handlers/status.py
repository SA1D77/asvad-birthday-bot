"""System status screen. Never shows secrets (token, API key, codes)."""

from __future__ import annotations

import html
import time
from datetime import timedelta

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from ... import __version__
from ...clock import iso, parse_iso
from ...context import AppContext
from ...i18n import t
from ..middlewares import IsAdmin
from ..ui import labels

router = Router(name="status")
router.message.filter(F.chat.type == "private", IsAdmin)


def _fmt(ctx: AppContext, value: str | None) -> str:
    dt = parse_iso(value)
    return dt.astimezone(ctx.config.tz).strftime("%d.%m.%Y %H:%M") if dt else "—"


def status_text(ctx: AppContext, lang: str) -> str:
    text = _base_status(ctx, lang)
    unreachable = ctx.notifier.unreachable()
    if unreachable:
        ids = ", ".join(f"<code>{uid}</code>" for uid in sorted(unreachable))
        text += "\n\n" + t(lang, "status_unreachable", ids=ids)
    return text


def _base_status(ctx: AppContext, lang: str) -> str:
    c = ctx.employees.counts()
    uptime = timedelta(seconds=int(time.monotonic() - ctx.started_monotonic))
    next_run = ctx.delivery.next_run()
    since = iso(ctx.clock.now() - timedelta(days=7))
    gemini = ctx.gemini.status
    group = ctx.settings.get("group_title") or (str(ctx.settings.group_chat_id or "") or t(lang, "not_set"))
    return t(
        lang,
        "status_text",
        version=__version__,
        uptime=str(uptime),
        active=c["active"],
        linked=c["linked"],
        unlinked=c["unlinked"],
        members=c["members"],
        auto=t(lang, "on" if ctx.settings.get_bool("auto_enabled") else "off"),
        approval=t(lang, "on" if ctx.settings.get_bool("approval_mode") else "off"),
        group=html.escape(group),
        next_run=next_run.strftime("%d.%m.%Y %H:%M") if next_run else "—",
        last_run=_fmt(ctx, ctx.settings.get("last_scheduler_run")),
        last_success=_fmt(ctx, ctx.settings.get("last_scheduler_success")),
        last_sent=_fmt(ctx, ctx.deliveries.last_sent_at()),
        failures=ctx.deliveries.recent_failures(since),
        gemini=html.escape(t(lang, f"gemini_{gemini.split(':')[0]}", detail=gemini.partition(":")[2])),
        model=html.escape(ctx.gemini.model),
        g_req=ctx.gemini.stats.requests,
        g_ok=ctx.gemini.stats.successes,
        g_fail=ctx.gemini.stats.failures,
        last_backup=_fmt(ctx, ctx.settings.get("last_backup_at")),
        tz=ctx.config.timezone_name,
    )


async def send_status(message: Message, ctx: AppContext, lang: str) -> None:
    await message.answer(status_text(ctx, lang))


@router.message(F.text.in_(labels("menu_status")))
async def status(message: Message, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await state.clear()
    await send_status(message, ctx, lang)
