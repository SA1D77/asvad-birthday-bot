"""System status screen. Never shows secrets (token, API key).

Infrastructure health (process, database, scheduler heartbeat) is reported separately from
operational readiness (group configured, employees present, automatic sending on).
"""

from __future__ import annotations

import html
import json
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
from ..readiness import assess
from ..ui import labels
from .gemini_admin import status_label as gemini_status_label

router = Router(name="status")
router.message.filter(F.chat.type == "private", IsAdmin)


def _fmt(ctx: AppContext, value: str | None) -> str:
    dt = parse_iso(value)
    return dt.astimezone(ctx.config.tz).strftime("%d.%m.%Y %H:%M") if dt else "—"


def _last_import(ctx: AppContext, lang: str) -> tuple[str, str, str]:
    row = ctx.batches.last_applied()
    if row is None:
        return "—", "—", "—"
    try:
        stats = json.loads(row["stats_json"] or "{}")
    except ValueError:
        stats = {}
    source = str(stats.get("source") or "")
    mode = str(stats.get("mode") or "")
    return (
        _fmt(ctx, row["finished_at"] or row["created_at"]),
        t(lang, f"imp_source_{source}", _default=source or "—")
        if source != "sheet"
        else ", ".join(stats.get("sheets") or [])[:60],
        t(lang, f"imp_mode_name_{mode}", _default=mode or "—"),
    )


def status_text(ctx: AppContext, lang: str) -> str:
    c = ctx.employees.counts()
    r = assess(ctx)
    uptime = timedelta(seconds=int(time.monotonic() - ctx.started_monotonic))
    next_run = ctx.delivery.next_run()
    since = iso(ctx.clock.now() - timedelta(days=7))
    chat_id = ctx.settings.group_chat_id
    if chat_id is None:
        group = t(lang, "group_state_missing")
    else:
        group = t(lang, "group_state_set", title=html.escape(ctx.settings.get("group_title") or str(chat_id)))
    imported_at, source, mode = _last_import(ctx, lang)
    tg = ctx.api_health.recent()
    tg_line = ", ".join(f"{t(lang, f'tgerr_{k}', _default=k)}: {v}" for k, v in sorted(tg.items())) or "0"
    unreachable = ctx.notifier.unreachable()
    readiness = t(lang, f"ready_{r.state}")
    if r.missing:
        readiness += " (" + ", ".join(t(lang, f"ready_missing_{m}") for m in r.missing) + ")"
    text = t(
        lang,
        "status_text",
        version=__version__,
        uptime=str(uptime),
        tz=ctx.config.timezone_name,
        readiness=readiness,
        active=c["active"],
        inactive=c["inactive"],
        imported_at=imported_at,
        source=html.escape(source),
        mode=html.escape(mode),
        group=group,
        auto=t(lang, "on" if ctx.settings.get_bool("auto_enabled") else "off"),
        approval=t(lang, "on" if ctx.settings.get_bool("approval_mode") else "off"),
        send_time=html.escape(ctx.settings.get("send_time")),
        next_run=next_run.strftime("%d.%m.%Y %H:%M") if next_run else "—",
        last_run=_fmt(ctx, ctx.settings.get("last_scheduler_run")),
        last_success=_fmt(ctx, ctx.settings.get("last_scheduler_success")),
        last_sent=_fmt(ctx, ctx.deliveries.last_sent_at()),
        failures=ctx.deliveries.recent_failures(since),
        uncertain=len(ctx.deliveries.with_status(("uncertain",))),
        gemini=html.escape(gemini_status_label(ctx, lang)),
        model=html.escape(ctx.gemini.model),
        g_req=ctx.gemini.stats.requests,
        g_ok=ctx.gemini.stats.successes,
        g_fail=ctx.gemini.stats.failures,
        tg_errors=html.escape(tg_line),
        db=t(lang, "db_ok" if r.db_ok else "db_corrupt"),
        last_backup=_fmt(ctx, ctx.settings.get("last_backup_at")),
        unreachable=len(unreachable),
    )
    if unreachable:
        ids = ", ".join(f"<code>{uid}</code>" for uid in sorted(unreachable))
        text += "\n\n" + t(lang, "status_unreachable", ids=ids)
    return text


async def send_status(message: Message, ctx: AppContext, lang: str) -> None:
    await message.answer(status_text(ctx, lang))


@router.message(F.text.in_(labels("menu_status")))
async def status(message: Message, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await state.clear()
    await send_status(message, ctx, lang)
