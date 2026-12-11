"""Settings -> Google Gemini (owners only): status, connection check, generation test, diagnostics.

* The API key is never shown, logged or changed here; it stays in ``.env``.
* "Check connection" reads model metadata only - it generates nothing.
* "Test generation" makes ONE real request (it consumes API quota), needs a confirmation, is rate
  limited and never bypasses an active quota/credential pause.
* Changing the model is done in ``.env`` (GEMINI_MODEL) followed by a container restart, so the bot
  can never switch itself to another (possibly paid) model.
"""

from __future__ import annotations

import html
from datetime import datetime

from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...context import AppContext
from ...i18n import t
from ...services.gemini import KINDS
from ..callbacks import Gm, Set
from ..middlewares import IsOwner
from ..ui import answer_cb, plain_excerpt, show

router = Router(name="gemini")
router.callback_query.filter(IsOwner)


def kind_label(lang: str, kind: str) -> str:
    return t(lang, f"gemini_kind_{kind}", _default=kind)


def status_label(ctx: AppContext, lang: str) -> str:
    status = ctx.gemini.status
    head, _, kind = status.partition(":")
    if head == "ok" and ctx.gemini.stats.successes == 0:
        return t(lang, "gemini_ok_untested")
    return t(lang, f"gemini_{head}", detail=kind_label(lang, kind) if kind else "")


def _when(ctx: AppContext, ts: float | None) -> str:
    if ts is None:
        return "—"
    return datetime.fromtimestamp(ts, ctx.config.tz).strftime("%d.%m.%Y %H:%M")


def gemini_text(ctx: AppContext, lang: str) -> str:
    g = ctx.gemini
    st = g.stats
    lines = [
        t(lang, "gm_title"),
        "",
        t(lang, "gm_status", status=html.escape(status_label(ctx, lang))),
        t(lang, "gm_model", model=html.escape(g.model)),
        t(lang, "gm_counts", req=st.requests, ok=st.successes, fail=st.failures, rejected=st.rejected_outputs),
        t(lang, "gm_fallback"),
        t(lang, "gm_last_ok", when=_when(ctx, st.last_success_ts)),
    ]
    if st.last_error:
        lines.append(
            t(lang, "gm_last_error", kind=kind_label(lang, st.last_error), when=_when(ctx, st.last_failure_ts))
        )
        lines.append("")
        lines.append(t(lang, f"gemini_help_{st.last_error}", _default=t(lang, "gemini_help_unexpected")))
    if g.pause_remaining > 0:
        lines.append(t(lang, "gm_paused_for", minutes=int(g.pause_remaining // 60) + 1))
    lines.append("")
    lines.append(t(lang, "gm_auto_continue"))
    return "\n".join(lines)


def _menu(lang: str) -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_gm_check"), callback_data=Gm(act="check"))
    b.button(text=t(lang, "btn_gm_test"), callback_data=Gm(act="ask_test"))
    b.button(text=t(lang, "btn_gm_diag"), callback_data=Gm(act="diag"))
    b.button(text=t(lang, "btn_gm_model"), callback_data=Gm(act="model"))
    b.button(text=t(lang, "btn_back"), callback_data=Set(act="home"))
    b.adjust(2, 2, 1)
    return b


def _back(lang: str) -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_back"), callback_data=Gm(act="home"))
    return b


@router.callback_query(Gm.filter(F.act == "home"))
async def gemini_home(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    await answer_cb(query)
    await show(query, gemini_text(ctx, lang), _menu(lang).as_markup())


@router.callback_query(Gm.filter(F.act == "check"))
async def gemini_check(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    await answer_cb(query, t(lang, "gm_checking"))
    result = await ctx.gemini.check_connection()
    ctx.audit.log(query.from_user.id, "gemini_check", ok=result.ok, kind=result.kind)
    if result.ok:
        text = t(lang, "gm_check_ok", model=html.escape(result.detail))
    else:
        text = (
            t(lang, "gm_check_failed", kind=kind_label(lang, result.kind))
            + "\n\n"
            + t(lang, f"gemini_help_{result.kind}", _default=t(lang, "gemini_help_unexpected"))
        )
    await show(query, text, _back(lang).as_markup())


@router.callback_query(Gm.filter(F.act == "ask_test"))
async def gemini_ask_test(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    await answer_cb(query)
    wait = ctx.gemini.manual_test_wait()
    if not ctx.gemini.enabled:
        await show(query, t(lang, "gemini_help_disabled"), _back(lang).as_markup())
        return
    if wait > 0:
        await show(query, t(lang, "gm_test_wait", seconds=int(wait) + 1), _back(lang).as_markup())
        return
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_gm_test_run"), callback_data=Gm(act="test"))
    b.button(text=t(lang, "btn_cancel"), callback_data=Gm(act="home"))
    b.adjust(1)
    await show(query, t(lang, "gm_test_confirm"), b.as_markup())


@router.callback_query(Gm.filter(F.act == "test"))
async def gemini_test(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    await answer_cb(query, t(lang, "gm_testing"))
    result = await ctx.gemini.test_generation(lang if lang in ("ru", "uz") else "ru")
    ctx.audit.log(query.from_user.id, "gemini_test", ok=result.ok, kind=result.kind)
    if result.ok:
        text = t(lang, "gm_test_ok", text=plain_excerpt(html.escape(result.text), 1500))
    elif result.kind == "cooldown":
        text = t(lang, "gm_test_wait", seconds=result.detail)
    else:
        text = (
            t(lang, "gm_check_failed", kind=kind_label(lang, result.kind))
            + "\n\n"
            + t(lang, f"gemini_help_{result.kind}", _default=t(lang, "gemini_help_unexpected"))
        )
    await show(query, text, _back(lang).as_markup())


@router.callback_query(Gm.filter(F.act == "diag"))
async def gemini_diag(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    await answer_cb(query)
    st = ctx.gemini.stats
    lines = [t(lang, "gm_diag_title")]
    if st.by_error:
        for kind in KINDS:
            if kind in st.by_error:
                lines.append(f"• {kind_label(lang, kind)}: {st.by_error[kind]}")
    else:
        lines.append(t(lang, "gm_diag_no_errors"))
    if st.last_error_detail:
        lines.append(t(lang, "gm_diag_detail", detail=html.escape(st.last_error_detail)))
    elif st.last_error:
        lines.append(t(lang, "gm_diag_no_detail"))
    lines.append(t(lang, "gm_diag_manual", n=st.manual_tests))
    lines.append("")
    lines.append(t(lang, "gm_links"))
    await show(query, "\n".join(lines), _back(lang).as_markup())


@router.callback_query(Gm.filter(F.act == "model"))
async def gemini_model(query: CallbackQuery, ctx: AppContext, lang: str) -> None:
    await answer_cb(query)
    text = t(
        lang,
        "gm_model_info",
        model=html.escape(ctx.gemini.model),
        timeout=int(ctx.config.gemini_timeout_seconds),
        retries=ctx.config.gemini_max_retries,
        key_state=t(lang, "gm_key_set" if ctx.config.gemini_enabled else "gm_key_missing"),
    )
    await show(query, text, _back(lang).as_markup())
