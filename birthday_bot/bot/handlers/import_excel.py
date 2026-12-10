"""Excel import through Telegram: choose mode -> upload -> preview -> explicit confirmation.

Modes (see ``services.importer``): "merge" (default; never deactivates anyone) and
"replace" (the file becomes the full list; missing employees are deactivated after a second,
explicit confirmation and a verified backup).

The file is downloaded into memory only (never written to disk) and discarded
after parsing. Nothing about its contents is logged.
"""

from __future__ import annotations

import html
import io
import logging

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...context import AppContext
from ...i18n import t
from ...models import Role
from ...services.excel_parser import RowIssue, SpreadsheetError
from ...services.importer import IMPORT_MODES, ImportError_, ImportPlan
from ..callbacks import Cfm, Imp, Nav, is_fresh, now_minutes
from ..middlewares import IsAdmin
from ..states import ImportFlow
from ..ui import MESSAGE_LIMIT, answer_cb, cancel_keyboard, clip_lines, labels, menu_for, show, yes_no

LOG = logging.getLogger(__name__)
router = Router(name="import")
router.message.filter(F.chat.type == "private", IsAdmin)
router.callback_query.filter(IsAdmin)

PREVIEW_LINES = 12


@router.message(F.text.in_(labels("menu_import")))
async def import_start(message: Message, lang: str, state: FSMContext) -> None:
    await state.clear()
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_import_mode_merge"), callback_data=Nav(to="imp_mode", arg="merge"))
    b.button(text=t(lang, "btn_import_mode_replace"), callback_data=Nav(to="imp_mode", arg="replace"))
    b.adjust(1)
    await message.answer(t(lang, "import_choose_mode"), reply_markup=b.as_markup())


@router.callback_query(Nav.filter(F.to == "imp_mode"))
async def import_mode(query: CallbackQuery, callback_data: Nav, ctx: AppContext, lang: str, state: FSMContext) -> None:
    mode = callback_data.arg if callback_data.arg in IMPORT_MODES else "merge"
    await state.set_state(ImportFlow.waiting_file)
    await state.update_data(import_mode=mode)
    await query.answer()
    if isinstance(query.message, Message):
        # A new message: the instructions carry a reply keyboard ("Cancel"), which an edit cannot add.
        await query.message.answer(
            t(lang, f"import_mode_{mode}_selected")
            + "\n\n"
            + t(lang, "import_instructions", mb=ctx.config.max_upload_mb),
            reply_markup=cancel_keyboard(lang),
        )


def _issue_line(lang: str, issue: RowIssue) -> str:
    where = (
        t(lang, "issue_where", sheet=html.escape(issue.sheet), row=issue.row) if issue.row else html.escape(issue.sheet)
    )
    name = f" — {html.escape(issue.name)}" if issue.name else ""
    return f"• {where}{name}: {t(lang, f'row_{issue.code}', _default=issue.code)}"


def render_preview(plan: ImportPlan, lang: str) -> str:
    p = plan.parse
    s = plan.stats()
    lines = [
        t(lang, f"import_preview_title_{plan.mode}"),
        t(
            lang,
            "import_sheets",
            used=html.escape(", ".join(p.sheets_used)) or "—",
            skipped=html.escape(", ".join(p.sheets_skipped)) or "—",
        ),
        t(lang, "import_stats", **s),
    ]
    if plan.date_changes:
        lines.append("\n" + t(lang, "import_date_changes"))
        for change, _ in plan.date_changes[:PREVIEW_LINES]:
            old = f"{change.old[0]:02d}.{change.old[1]:02d}"
            new = f"{change.new[0]:02d}.{change.new[1]:02d}"
            lines.append(f"• {html.escape(change.full_name)}: {old} → {new}")
    problems = p.errors + p.conflicts
    if problems:
        lines.append("\n" + t(lang, "import_errors_header", n=len(problems)))
        lines.extend(_issue_line(lang, i) for i in problems[:PREVIEW_LINES])
        if len(problems) > PREVIEW_LINES:
            lines.append(t(lang, "import_more_in_report", n=len(problems) - PREVIEW_LINES))
    if plan.ambiguous:
        lines.append("\n" + t(lang, "import_ambiguous", n=len(plan.ambiguous)))
    if p.warnings:
        lines.append(t(lang, "import_warnings", n=len(p.warnings)))
    if plan.deactivate:
        lines.append("\n" + t(lang, "import_will_deactivate", n=len(plan.deactivate)))
        for e in plan.deactivate[:PREVIEW_LINES]:
            lines.append(f"• {html.escape(e.full_name)} — {e.birthday_label}")
        if len(plan.deactivate) > PREVIEW_LINES:
            lines.append(t(lang, "import_more_in_report", n=len(plan.deactivate) - PREVIEW_LINES))
    elif plan.missing:
        lines.append("\n" + t(lang, "import_missing", n=len(plan.missing)))
    if plan.replace_blocker:
        footer_key = f"import_err_{plan.replace_blocker}"
    elif plan.change_count == 0:
        footer_key = "import_nothing_to_apply"
    else:
        footer_key = f"import_confirm_hint_{plan.mode}"
    footer = "\n\n" + t(lang, footer_key)
    # Drop whole lines if the preview is too long; slicing could cut an HTML tag or entity in half.
    body = clip_lines(lines, t(lang, "import_preview_truncated"), MESSAGE_LIMIT - len(footer))
    return body + footer


def full_report(plan: ImportPlan, lang: str) -> bytes:
    p = plan.parse
    out = io.StringIO()
    out.write(t(lang, "report_title") + "\n\n")
    sections = [
        ("report_errors", p.errors + p.conflicts),
        ("report_duplicates", p.duplicates),
        ("report_warnings", p.warnings),
    ]
    for key, issues in sections:
        out.write(f"== {t(lang, key)} ({len(issues)}) ==\n")
        for i in issues:
            out.write(html.unescape(_issue_line(lang, i)) + "\n")
        out.write("\n")
    out.write(f"== {t(lang, 'report_new')} ({len(plan.new)}) ==\n")
    for r in plan.new:
        out.write(f"• {r.full_name} — {r.day:02d}.{r.month:02d}\n")
    out.write(f"\n== {t(lang, 'report_ambiguous')} ({len(plan.ambiguous)}) ==\n")
    for r in plan.ambiguous:
        out.write(f"• {r.full_name} — {r.day:02d}.{r.month:02d}\n")
    missing_title = t(lang, "report_deactivate" if plan.deactivate else "report_missing")
    out.write(f"\n== {missing_title} ({len(plan.missing)}) ==\n")
    for e in plan.missing:
        out.write(f"• {e.full_name} — {e.birthday_label}\n")
    return out.getvalue().encode("utf-8")


def preview_markup(plan: ImportPlan, lang: str) -> InlineKeyboardMarkup:
    ts = now_minutes()
    b = InlineKeyboardBuilder()
    if plan.change_count and plan.replace_blocker is None:
        if plan.mode == "replace":
            b.button(
                text=t(lang, "btn_import_replace", n=plan.change_count),
                callback_data=Imp(act="ask_replace", id=plan.batch_id, ts=ts),
            )
        else:
            b.button(
                text=t(lang, "btn_import_apply", n=plan.change_count),
                callback_data=Imp(act="apply", id=plan.batch_id, ts=ts),
            )
    b.button(text=t(lang, "btn_import_report"), callback_data=Imp(act="report", id=plan.batch_id, ts=ts))
    b.button(text=t(lang, "btn_cancel"), callback_data=Imp(act="cancel", id=plan.batch_id, ts=ts))
    b.adjust(1)
    return b.as_markup()


@router.message(F.document)
async def receive_file(message: Message, bot: Bot, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
    # A file sent without choosing a mode is imported in the safe "merge" mode.
    mode = str((await state.get_data()).get("import_mode", "merge"))
    await state.clear()
    doc = message.document
    assert doc is not None and message.from_user is not None
    name = doc.file_name or "file.xlsx"
    if not name.lower().endswith(".xlsx"):
        await message.answer(t(lang, "import_err_file_not_xlsx"), reply_markup=menu_for(lang, role))
        return
    if (doc.file_size or 0) > ctx.config.max_upload_bytes:
        await message.answer(
            t(lang, "import_err_file_too_large", mb=ctx.config.max_upload_mb), reply_markup=menu_for(lang, role)
        )
        return
    # This status line carries the main-menu *reply* keyboard (it replaces the one-time
    # "Cancel" keyboard shown while waiting for the file). Telegram never allows editing a
    # message sent with a reply keyboard ("message can't be edited"), so every result below
    # is sent as a NEW message instead of being edited into this one.
    await message.answer(t(lang, "import_processing"), reply_markup=menu_for(lang, role))
    buffer = io.BytesIO()
    try:
        await bot.download(doc, destination=buffer, timeout=60)
        data = buffer.getvalue()
        result = await ctx.importer.parse(data, ctx.delivery.now_local().date())
    except SpreadsheetError as exc:
        await message.answer(t(lang, f"import_err_{exc.code}", mb=ctx.config.max_upload_mb))
        return
    except Exception:
        LOG.exception("Excel import failed before preview")
        await message.answer(t(lang, "import_err_file_corrupt"))
        return
    finally:
        buffer.close()  # drop the uploaded bytes from memory
    if not result.records and not result.errors and not result.conflicts:
        await message.answer(t(lang, "import_err_no_headers"))
        return  # nothing to preview: no import batch is created
    plan = ctx.importer.build_plan(result, message.from_user.id, name, mode)
    ctx.audit.log(message.from_user.id, "import_preview", f"batch:{plan.batch_id}", **plan.stats())
    try:
        await message.answer(render_preview(plan, lang), reply_markup=preview_markup(plan, lang))
    except Exception:
        # Without a delivered preview nobody can confirm this batch: close it so it can never be
        # applied, then let the error handler report the failure. The database is untouched.
        ctx.importer.discard(plan.batch_id, message.from_user.id, "failed")
        raise


@router.message(F.text, ImportFlow.waiting_file)
async def waiting_file_text(message: Message, lang: str) -> None:
    await message.answer(t(lang, "import_send_file"))


@router.callback_query(Imp.filter())
async def import_action(query: CallbackQuery, callback_data: Imp, bot: Bot, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    user_id = query.from_user.id
    act = callback_data.act
    if act == "cancel":
        ctx.importer.cancel(callback_data.id, user_id)
        await query.answer()
        await show(query, t(lang, "import_cancelled"))
        return
    try:
        plan = ctx.importer.get_plan(callback_data.id, user_id)
    except ImportError_ as exc:
        await query.answer(t(lang, f"import_err_{exc.code}"), show_alert=True)
        return
    if act == "report":
        await query.answer()
        await bot.send_document(user_id, BufferedInputFile(full_report(plan, lang), filename="import-report.txt"))
        return
    if act == "ask_replace" and plan.mode == "replace" and plan.replace_blocker is None:
        # Second step: the replacement deactivates people, so it is confirmed separately.
        await query.answer()
        await show(
            query,
            t(
                lang,
                "confirm_import_replace",
                new=len(plan.new),
                updated=len(plan.date_changes),
                reactivated=len(plan.reactivate),
                deactivate=len(plan.deactivate),
            ),
            yes_no(
                lang,
                Cfm(act="imp_replace", id=plan.batch_id, ts=now_minutes()).pack(),
                Imp(act="cancel", id=plan.batch_id, ts=now_minutes()).pack(),
            ),
        )
        return
    if act == "apply" and plan.mode == "merge":
        await _apply(query, ctx, lang, plan.batch_id)
        return
    await query.answer()


@router.callback_query(Cfm.filter(F.act == "imp_replace"))
async def import_apply_replace(query: CallbackQuery, callback_data: Cfm, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    try:
        plan = ctx.importer.get_plan(callback_data.id, query.from_user.id)
    except ImportError_ as exc:
        await query.answer(t(lang, f"import_err_{exc.code}"), show_alert=True)
        return
    if plan.mode != "replace":
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    await _apply(query, ctx, lang, plan.batch_id)


async def _apply(query: CallbackQuery, ctx: AppContext, lang: str, batch_id: int) -> None:
    await answer_cb(query, t(lang, "import_applying"))
    try:
        outcome = await ctx.importer.apply(batch_id, query.from_user.id)
    except ImportError_ as exc:
        await show(query, t(lang, f"import_err_{exc.code}"))
        return
    await show(
        query,
        t(
            lang,
            "import_done",
            added=outcome.added,
            updated=outcome.updated,
            reactivated=outcome.reactivated,
            deactivated=outcome.deactivated,
            backup=html.escape(outcome.backup_file or "—"),
        ),
    )
