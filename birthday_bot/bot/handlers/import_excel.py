"""Excel import through Telegram (v2.1.1).

upload -> analysis (per worksheet) -> explicit source choice -> mode -> preview -> confirm -> apply

* The workbook is analyzed sheet by sheet; general lists and monthly sheets are never combined
  silently. The administrator picks monthly sheets, a general list, all sheets or a custom set.
* Modes (see ``services.importer``): "merge" never deactivates anyone; "replace" makes the
  selected dataset the complete list (missing employees are deactivated, never deleted) after a
  second confirmation and a verified backup.
* Every button carries the session's current single-use token: changing the source or the mode
  issues a new token, so a button from an older screen can never apply a different plan.
* The file is downloaded into memory only (never written to disk) and discarded after
  parsing. Nothing about its contents is logged; reports are sent only in this private chat.
"""

from __future__ import annotations

import html
import io
import logging

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from openpyxl import Workbook
from openpyxl.styles import Font

from ...context import AppContext
from ...i18n import t
from ...models import Role
from ...services.excel_parser import SHEET_MONTHLY, RowIssue, SpreadsheetError, WorkbookAnalysis
from ...services.export import safe_cell
from ...services.importer import ImportError_, ImportPlan, ImportSession, file_digest
from ..callbacks import Imp, Nav, is_fresh, now_minutes
from ..middlewares import IsAdmin
from ..states import ImportFlow
from ..telegram_safety import download_with_retry, report_after_commit
from ..ui import MESSAGE_LIMIT, answer_cb, cancel_keyboard, clip_lines, labels, menu_for, show

LOG = logging.getLogger(__name__)
router = Router(name="import")
router.message.filter(F.chat.type == "private", IsAdmin)
router.callback_query.filter(IsAdmin)

PREVIEW_LINES = 12
LIST_PAGE = 20


def _cb(session_id: int, token: str, act: str, arg: str = "") -> str:
    return Imp(act=act, id=session_id, ts=now_minutes(), tok=token, arg=arg).pack()


# ---------------------------------------------------------------------------
# Step 1: instructions and upload
# ---------------------------------------------------------------------------
@router.message(F.text.in_(labels("menu_import")))
async def import_start(message: Message, ctx: AppContext, lang: str, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(ImportFlow.waiting_file)
    await message.answer(
        t(lang, "import_instructions", mb=ctx.config.max_upload_mb), reply_markup=cancel_keyboard(lang)
    )


@router.callback_query(Nav.filter(F.to == "imp_mode"))
async def legacy_mode_button(query: CallbackQuery, lang: str) -> None:
    """Buttons of the v2.1.0 dialog (mode before upload) are obsolete."""
    await query.answer(t(lang, "err_expired"), show_alert=True)


@router.message(F.document)
async def receive_file(message: Message, bot: Bot, ctx: AppContext, lang: str, role: Role, state: FSMContext) -> None:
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
    # This status line carries the main-menu *reply* keyboard. Telegram never allows editing a
    # message sent with a reply keyboard ("message can't be edited"), so every following screen
    # is sent as a NEW message with an inline keyboard (and only those are edited later).
    await message.answer(t(lang, "import_processing"), reply_markup=menu_for(lang, role))
    try:
        data = await download_with_retry(bot, doc)
    except Exception:
        LOG.warning("Could not download the uploaded workbook from Telegram", exc_info=True)
        await message.answer(t(lang, "import_err_download"))
        return
    try:
        analysis = await ctx.importer.analyze(data, ctx.delivery.now_local().date())
    except SpreadsheetError as exc:
        await message.answer(t(lang, f"import_err_{exc.code}", mb=ctx.config.max_upload_mb))
        return
    except Exception:
        LOG.exception("Excel analysis failed")
        await message.answer(t(lang, "import_err_file_corrupt"))
        return
    digest = file_digest(data)
    del data  # drop the uploaded bytes from memory
    if not analysis.all_usable(include_hidden=True):
        await message.answer(t(lang, "import_err_no_headers"))
        return  # nothing to import: no batch is created
    session = ctx.importer.open_session(analysis, message.from_user.id, name, digest)
    ctx.audit.log(message.from_user.id, "import_analyze", f"batch:{session.id}", sheets=len(analysis.sheets))
    try:
        await message.answer(render_analysis(session, lang), reply_markup=analysis_markup(session, lang))
    except Exception:
        ctx.importer.discard(session.id, message.from_user.id, "failed")
        raise


@router.message(F.text, ImportFlow.waiting_file)
async def waiting_file_text(message: Message, lang: str) -> None:
    await message.answer(t(lang, "import_send_file"))


# ---------------------------------------------------------------------------
# Step 2: analysis and source selection
# ---------------------------------------------------------------------------
def _identities(analysis: WorkbookAnalysis, indices: list[int], hidden: bool) -> set[tuple[str, int, int]]:
    return {r.identity for r in analysis.select(indices, hidden).records}


def _sheet_icon(kind: str) -> str:
    return "📅" if kind == SHEET_MONTHLY else "📋"


def render_analysis(session: ImportSession, lang: str) -> str:
    a = session.analysis
    hidden = session.include_hidden
    monthly, general = a.monthly(hidden), a.general(hidden)
    lines = [
        t(lang, "imp_an_title", file=html.escape(session.file_name[:60])),
        t(lang, "imp_an_sheets", n=len(a.sheets)),
    ]
    if general:
        lines.append(t(lang, "imp_an_general", n=len(a.select(general, hidden).records), sheets=len(general)))
    if monthly:
        lines.append(t(lang, "imp_an_monthly", n=len(a.select(monthly, hidden).records), sheets=len(monthly)))
    if general and monthly:
        overlap = len(_identities(a, monthly, hidden) & _identities(a, general, hidden))
        lines.append(t(lang, "imp_an_overlap", n=overlap))
    lines.append(t(lang, "imp_an_union", n=len(a.select(a.all_usable(hidden), hidden).records)))
    lines.append("")
    for sheet in a.sheets:
        if sheet.usable and (sheet.visible or hidden):
            mark = " 🙈" if not sheet.visible else ""
            lines.append(f"{_sheet_icon(sheet.kind)} {html.escape(sheet.title)} — {sheet.unique_count(hidden)}{mark}")
        else:
            reason = "imp_sheet_hidden" if not sheet.visible else f"imp_sheet_{sheet.kind}"
            lines.append(f"▫️ {html.escape(sheet.title)} — {t(lang, reason)}")
    notes = []
    if a.hidden_sheets or a.hidden_rows:
        key = "imp_an_hidden_included" if hidden else "imp_an_hidden_excluded"
        notes.append(t(lang, key, sheets=len(a.hidden_sheets), rows=a.hidden_rows))
    if a.filter_uncertain:
        notes.append(t(lang, "imp_an_filter_uncertain"))
    if session.previous_upload:
        notes.append(t(lang, "imp_an_same_file", date=html.escape(session.previous_upload[:10])))
    if a.recommended() == "monthly":
        notes.append(t(lang, "imp_an_recommend_monthly"))
    if notes:
        lines.append("")
        lines.extend(notes)
    footer = "\n\n" + t(lang, "imp_an_choose")
    return clip_lines(lines, t(lang, "import_preview_truncated"), MESSAGE_LIMIT - len(footer)) + footer


def analysis_markup(session: ImportSession, lang: str) -> InlineKeyboardMarkup:
    a = session.analysis
    hidden = session.include_hidden
    sid, tok = session.id, session.token
    b = InlineKeyboardBuilder()
    usable = a.all_usable(hidden)
    monthly, general = a.monthly(hidden), a.general(hidden)
    star = "⭐ " if a.recommended() == "monthly" else ""
    if len(usable) == 1:
        only = next(s for s in a.sheets if s.index == usable[0])
        b.button(
            text=t(lang, "btn_imp_single", sheet=only.title[:30], n=only.unique_count(hidden)),
            callback_data=_cb(sid, tok, "sheet", str(only.index)),
        )
    else:
        if monthly:
            n = len(a.select(monthly, hidden).records)
            b.button(text=star + t(lang, "btn_imp_monthly", n=n), callback_data=_cb(sid, tok, "src", "monthly"))
        if len(general) == 1:
            n = len(a.select(general, hidden).records)
            b.button(text=t(lang, "btn_imp_general", n=n), callback_data=_cb(sid, tok, "src", "general"))
        else:
            for idx in general:  # several general lists: each one is offered individually
                sheet = a.sheets[idx]
                b.button(
                    text=t(lang, "btn_imp_sheet", sheet=sheet.title[:30], n=sheet.unique_count(hidden)),
                    callback_data=_cb(sid, tok, "sheet", str(idx)),
                )
        if monthly and general:
            n = len(a.select(usable, hidden).records)
            b.button(text=t(lang, "btn_imp_all", n=n), callback_data=_cb(sid, tok, "src", "all"))
        b.button(text=t(lang, "btn_imp_custom"), callback_data=_cb(sid, tok, "custom"))
    if a.has_hidden_data:
        key = "btn_imp_hidden_off" if hidden else "btn_imp_hidden_on"
        b.button(text=t(lang, key), callback_data=_cb(sid, tok, "hidden"))
    b.button(text=t(lang, "btn_cancel"), callback_data=_cb(sid, tok, "cancel"))
    b.adjust(1)
    return b.as_markup()


def custom_markup(session: ImportSession, lang: str) -> InlineKeyboardMarkup:
    a = session.analysis
    sid, tok = session.id, session.token
    b = InlineKeyboardBuilder()
    for idx in a.all_usable(session.include_hidden):
        sheet = a.sheets[idx]
        mark = "☑️" if idx in session.custom else "⬜"
        b.button(
            text=f"{mark} {_sheet_icon(sheet.kind)} {sheet.title[:28]} — {sheet.unique_count(session.include_hidden)}",
            callback_data=_cb(sid, tok, "tog", str(idx)),
        )
    if session.custom:
        n = len(a.select(sorted(session.custom), session.include_hidden).records)
        b.button(text=t(lang, "btn_imp_custom_done", n=n), callback_data=_cb(sid, tok, "src", "custom"))
    b.button(text=t(lang, "btn_back"), callback_data=_cb(sid, tok, "analysis"))
    b.button(text=t(lang, "btn_cancel"), callback_data=_cb(sid, tok, "cancel"))
    b.adjust(1)
    return b.as_markup()


def _source_label(lang: str, session: ImportSession) -> str:
    parse = session.parse
    if session.source == "sheet" and parse is not None and parse.sheets_used:
        return t(lang, "imp_source_sheet", sheet=html.escape(parse.sheets_used[0]))
    return t(lang, f"imp_source_{session.source}")


def render_source(session: ImportSession, lang: str) -> str:
    p = session.parse
    assert p is not None
    excluded = [s.title for s in session.analysis.sheets if s.title not in p.sheets_used]
    lines = [
        t(lang, "imp_src_title", source=_source_label(lang, session)),
        t(lang, "imp_src_sheets", n=len(p.sheets_used), names=html.escape(", ".join(p.sheets_used)[:600]) or "—"),
        t(lang, "imp_src_excluded", names=html.escape(", ".join(excluded)[:400]) or "—"),
        t(lang, "imp_src_unique", n=len(p.records)),
    ]
    if p.errors or p.conflicts or p.duplicates:
        lines.append(
            t(lang, "imp_src_problems", errors=len(p.errors), conflicts=len(p.conflicts), duplicates=len(p.duplicates))
        )
    lines.append("\n" + t(lang, "imp_src_choose_mode"))
    return "\n".join(lines)


def source_markup(session: ImportSession, lang: str) -> InlineKeyboardMarkup:
    sid, tok = session.id, session.token
    b = InlineKeyboardBuilder()
    b.button(text=t(lang, "btn_import_mode_merge"), callback_data=_cb(sid, tok, "mode", "merge"))
    b.button(text=t(lang, "btn_import_mode_replace"), callback_data=_cb(sid, tok, "mode", "replace"))
    b.button(text=t(lang, "btn_back"), callback_data=_cb(sid, tok, "analysis"))
    b.button(text=t(lang, "btn_cancel"), callback_data=_cb(sid, tok, "cancel"))
    b.adjust(1)
    return b.as_markup()


# ---------------------------------------------------------------------------
# Step 3: preview
# ---------------------------------------------------------------------------
def _issue_line(lang: str, issue: RowIssue) -> str:
    where = (
        t(lang, "issue_where", sheet=html.escape(issue.sheet), row=issue.row) if issue.row else html.escape(issue.sheet)
    )
    name = f" — {html.escape(issue.name)}" if issue.name else ""
    return f"• {where}{name}: {t(lang, f'row_{issue.code}', _default=issue.code)}"


def render_preview(plan: ImportPlan, lang: str, source_label: str = "") -> str:
    p = plan.parse
    excluded = list(p.sheets_skipped)
    lines = [
        t(lang, f"import_preview_title_{plan.mode}"),
        t(lang, "imp_pv_source", source=source_label or t(lang, f"imp_source_{p.source}", _default=p.source)),
        t(
            lang,
            "import_sheets",
            used=html.escape(", ".join(p.sheets_used)[:600]) or "—",
            skipped=html.escape(", ".join(excluded)[:300]) or "—",
        ),
    ]
    if len(p.per_sheet) > 1:
        lines.extend(f"📄 {html.escape(title)} — {n}" for title, n in p.per_sheet)
    hidden_key = "imp_pv_hidden_included" if p.hidden_included else "imp_pv_hidden_excluded"
    lines.append(
        t(
            lang,
            "imp_pv_stats",
            rows=p.rows_seen,
            visible=p.rows_seen - p.hidden_rows,
            hidden=t(lang, hidden_key, n=p.hidden_rows),
            valid=p.valid_rows,
            unique=len(p.records),
            duplicates=len(p.duplicates),
            errors=len(p.errors),
            conflicts=len(p.conflicts),
            ambiguous=len(plan.ambiguous),
        )
    )
    lines.append(
        t(
            lang,
            "imp_pv_changes",
            new=len(plan.new),
            unchanged=plan.unchanged,
            date_changes=len(plan.date_changes),
            reactivated=plan.reactivated_total,
            deactivate=len(plan.deactivate),
            active_before=plan.active_before,
            expected=plan.expected_active,
        )
    )
    if plan.date_changes:
        lines.append("\n" + t(lang, "import_date_changes"))
        for change, _ in plan.date_changes[:PREVIEW_LINES]:
            old = f"{change.old[0]:02d}.{change.old[1]:02d}"
            new = f"{change.new[0]:02d}.{change.new[1]:02d}"
            back = " ♻️" if change.reactivate else ""
            lines.append(f"• {html.escape(change.full_name)}: {old} → {new}{back}")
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
    if p.filter_uncertain:
        lines.append("\n" + t(lang, "imp_an_filter_uncertain"))
    if p.hidden_included and p.hidden_rows:
        lines.append("\n" + t(lang, "imp_pv_hidden_warning", n=p.hidden_rows))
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


def plan_rows(plan: ImportPlan, lang: str) -> list[tuple[str, str, int, int, str, int, str, str]]:
    """Every row of the selected dataset with its validation status and proposed operation.

    (name, greeting, day, month, sheet, row, status, operation) - no years, phones or other columns.
    """
    ops: dict[tuple[str, int], str] = {}
    for rec in plan.new:
        ops[(rec.sheet, rec.row)] = t(lang, "op_add")
    for change, rec in plan.date_changes:
        ops[(rec.sheet, rec.row)] = t(lang, "op_update_reactivate" if change.reactivate else "op_update")
    for _emp, rec in plan.reactivate:
        ops[(rec.sheet, rec.row)] = t(lang, "op_reactivate")
    for rec in plan.ambiguous:
        ops[(rec.sheet, rec.row)] = t(lang, "op_ambiguous")
    rows: list[tuple[str, str, int, int, str, int, str, str]] = []
    for rec in sorted(plan.parse.records, key=lambda r: (r.sheet, r.row)):
        op = ops.get((rec.sheet, rec.row), t(lang, "op_unchanged"))
        rows.append(
            (rec.full_name, rec.greeting_name, rec.day, rec.month, rec.sheet, rec.row, t(lang, "imp_st_valid"), op)
        )
    skipped = [(i, "op_skip_duplicate") for i in plan.parse.duplicates]
    skipped += [(i, "op_skip_invalid") for i in plan.parse.errors + plan.parse.conflicts]
    for issue, op in skipped:
        status = t(lang, f"row_{issue.code}", _default=issue.code)
        rows.append((issue.name, "", 0, 0, issue.sheet, issue.row, status, t(lang, op)))
    for e in plan.deactivate:
        rows.append((e.full_name, e.greeting_name, e.birth_day, e.birth_month, "—", 0, "—", t(lang, "op_deactivate")))
    return rows


def full_report(plan: ImportPlan, lang: str) -> bytes:
    p = plan.parse
    out = io.StringIO()
    out.write(t(lang, "report_title") + "\n\n")
    out.write(f"{t(lang, 'report_source')}: {', '.join(p.sheets_used)}\n")
    out.write(f"{t(lang, 'report_mode')}: {t(lang, f'imp_mode_name_{plan.mode}')}\n")
    out.write(f"{t(lang, 'report_expected')}: {plan.expected_active}\n\n")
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
    out.write(f"== {t(lang, 'report_all_rows')} ==\n")
    for name, _greeting, day, month, sheet, row, status, op in plan_rows(plan, lang):
        date = f"{day:02d}.{month:02d}" if day else "—"
        where = f"{sheet}:{row}" if row else sheet
        out.write(f"• {name} — {date} — {where} — {status} — {op}\n")
    out.write(f"\n== {t(lang, 'report_ambiguous')} ({len(plan.ambiguous)}) ==\n")
    for r in plan.ambiguous:
        out.write(f"• {r.full_name} — {r.day:02d}.{r.month:02d}\n")
    missing_title = t(lang, "report_deactivate" if plan.deactivate else "report_missing")
    out.write(f"\n== {missing_title} ({len(plan.missing)}) ==\n")
    for e in plan.missing:
        out.write(f"• {e.full_name} — {e.birthday_label}\n")
    return out.getvalue().encode("utf-8")


def preview_workbook(plan: ImportPlan, lang: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = t(lang, "report_sheet")[:31]
    ws.append([t(lang, f"pvx_{c}") for c in ("name", "greeting", "day", "month", "sheet", "row", "status", "op")])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for name, greeting, day, month, sheet, row, status, op in plan_rows(plan, lang):
        ws.append(
            [
                safe_cell(name),
                safe_cell(greeting),
                day or None,
                month or None,
                safe_cell(sheet),
                row or None,
                safe_cell(status),
                safe_cell(op),
            ]
        )
    for col, width in zip("ABCDEFGH", (40, 18, 6, 6, 16, 7, 30, 26), strict=True):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def render_list(plan: ImportPlan, lang: str, page: int) -> tuple[str, int]:
    rows = plan_rows(plan, lang)
    pages = max(1, (len(rows) + LIST_PAGE - 1) // LIST_PAGE)
    page = min(max(page, 0), pages - 1)
    lines = [t(lang, "imp_list_title", page=page + 1, pages=pages, n=len(rows))]
    for name, _g, day, month, sheet, row, _status, op in rows[page * LIST_PAGE : (page + 1) * LIST_PAGE]:
        date = f"{day:02d}.{month:02d}" if day else "—"
        where = f"{html.escape(sheet)}:{row}" if row else html.escape(sheet)
        lines.append(f"• {html.escape(name or '—')} — {date} · {where} · {html.escape(op)}")
    return clip_lines(lines, t(lang, "import_preview_truncated")), pages


def preview_markup(plan: ImportPlan, lang: str) -> InlineKeyboardMarkup:
    sid, tok = plan.batch_id, plan.token
    b = InlineKeyboardBuilder()
    if plan.change_count and plan.replace_blocker is None:
        if plan.needs_confirmation:
            key = "btn_import_replace" if plan.mode == "replace" else "btn_import_apply_confirm"
            b.button(text=t(lang, key, n=plan.change_count), callback_data=_cb(sid, tok, "ask"))
        else:
            b.button(text=t(lang, "btn_import_apply", n=plan.change_count), callback_data=_cb(sid, tok, "apply"))
    b.button(text=t(lang, "btn_imp_list"), callback_data=_cb(sid, tok, "list", "0"))
    b.button(text=t(lang, "btn_import_report"), callback_data=_cb(sid, tok, "report"))
    b.button(text=t(lang, "btn_imp_xlsx"), callback_data=_cb(sid, tok, "xlsx"))
    b.button(text=t(lang, "btn_back"), callback_data=_cb(sid, tok, "srcview"))
    b.button(text=t(lang, "btn_cancel"), callback_data=_cb(sid, tok, "cancel"))
    b.adjust(1, 3, 2) if plan.change_count and plan.replace_blocker is None else b.adjust(3, 2)
    return b.as_markup()


# ---------------------------------------------------------------------------
# Callback dispatcher
# ---------------------------------------------------------------------------
@router.callback_query(Imp.filter())
async def import_action(query: CallbackQuery, callback_data: Imp, bot: Bot, ctx: AppContext, lang: str) -> None:
    if not is_fresh(callback_data.ts):
        await query.answer(t(lang, "err_expired"), show_alert=True)
        return
    user_id = query.from_user.id
    act, sid, tok = callback_data.act, callback_data.id, callback_data.tok
    if act == "cancel":
        try:
            ctx.importer.get_session(sid, user_id, tok)
        except ImportError_:
            # Legacy (v2.1.0) previews have no session; they are bound to their plan token instead.
            try:
                ctx.importer.get_plan(sid, user_id, tok or None)
            except ImportError_:
                await query.answer(t(lang, "err_expired"), show_alert=True)
                return
        ctx.importer.cancel(sid, user_id)
        await answer_cb(query)
        await show(query, t(lang, "import_cancelled"))
        return
    if act in ("list", "pv", "report", "xlsx", "ask", "apply", "confirm"):
        await _plan_action(query, callback_data, bot, ctx, lang)
        return
    try:
        session = ctx.importer.get_session(sid, user_id, tok)
    except ImportError_ as exc:
        await query.answer(t(lang, f"import_err_{exc.code}"), show_alert=True)
        return
    await answer_cb(query)
    if act == "analysis":
        session.rotate()
        await show(query, render_analysis(session, lang), analysis_markup(session, lang))
    elif act == "hidden":
        session.include_hidden = not session.include_hidden
        session.custom.clear()
        session.rotate()
        await show(query, render_analysis(session, lang), analysis_markup(session, lang))
    elif act == "custom":
        session.rotate()
        await show(query, t(lang, "imp_custom_title"), custom_markup(session, lang))
    elif act == "tog":
        idx = _int(callback_data.arg)
        if idx is not None and idx in session.analysis.all_usable(session.include_hidden):
            session.custom.symmetric_difference_update({idx})
        session.rotate()
        await show(query, t(lang, "imp_custom_title"), custom_markup(session, lang))
    elif act in ("src", "sheet"):
        source = callback_data.arg if act == "src" else "sheet"
        idx = _int(callback_data.arg) if act == "sheet" else None
        if source not in ("monthly", "general", "all", "custom", "sheet") or (
            act == "sheet" and idx not in session.analysis.all_usable(session.include_hidden)
        ):
            await show(query, t(lang, "err_expired"))
            return
        if source == "custom" and not session.custom:
            await show(query, t(lang, "imp_custom_title"), custom_markup(session, lang))
            return
        ctx.importer.choose_source(session, source, idx)
        await show(query, render_source(session, lang), source_markup(session, lang))
    elif act == "srcview" and session.parse is not None:
        session.rotate()
        await show(query, render_source(session, lang), source_markup(session, lang))
    elif act == "mode" and session.parse is not None and callback_data.arg in ("merge", "replace"):
        plan = ctx.importer.plan_session(session, callback_data.arg)
        ctx.audit.log(user_id, "import_preview", f"batch:{plan.batch_id}", **_audit_stats(plan))
        await show(query, render_preview(plan, lang, _source_label(lang, session)), preview_markup(plan, lang))
    else:
        await show(query, t(lang, "err_expired"))


def _int(value: str) -> int | None:
    return int(value) if value.isdigit() else None


def _audit_stats(plan: ImportPlan) -> dict[str, object]:
    s = plan.stats()
    return {k: s[k] for k in ("mode", "source", "valid", "errors", "new", "deactivate", "expected_active")}


async def _plan_action(query: CallbackQuery, data: Imp, bot: Bot, ctx: AppContext, lang: str) -> None:
    user_id = query.from_user.id
    try:
        plan = ctx.importer.get_plan(data.id, user_id, data.tok)
    except ImportError_ as exc:
        await query.answer(t(lang, f"import_err_{exc.code}"), show_alert=True)
        return
    if data.act == "report":
        await answer_cb(query)
        await bot.send_document(user_id, BufferedInputFile(full_report(plan, lang), filename="import-report.txt"))
        return
    if data.act == "xlsx":
        await answer_cb(query)
        await bot.send_document(
            user_id, BufferedInputFile(preview_workbook(plan, lang), filename="import-preview.xlsx")
        )
        return
    if data.act == "pv":
        await answer_cb(query)
        await show(query, render_preview(plan, lang), preview_markup(plan, lang))
        return
    if data.act == "list":
        await answer_cb(query)
        page = _int(data.arg) or 0
        text, pages = render_list(plan, lang, page)
        b = InlineKeyboardBuilder()
        nav = []
        if page > 0:
            nav.append(("◀️", _cb(plan.batch_id, plan.token, "list", str(page - 1))))
        if page + 1 < pages:
            nav.append(("▶️", _cb(plan.batch_id, plan.token, "list", str(page + 1))))
        for label, cb in nav:
            b.button(text=label, callback_data=cb)
        b.button(text=t(lang, "btn_imp_back_preview"), callback_data=_cb(plan.batch_id, plan.token, "pv"))
        b.adjust(len(nav) or 1, 1)
        await show(query, text, b.as_markup())
        return
    if data.act == "ask":
        if plan.replace_blocker is not None or not plan.change_count:
            await query.answer(t(lang, "err_expired"), show_alert=True)
            return
        await answer_cb(query)
        key = "confirm_import_replace" if plan.mode == "replace" else "confirm_import_ack"
        b = InlineKeyboardBuilder()
        b.button(text=t(lang, "btn_confirm"), callback_data=_cb(plan.batch_id, plan.token, "confirm"))
        b.button(text=t(lang, "btn_cancel"), callback_data=_cb(plan.batch_id, plan.token, "cancel"))
        b.adjust(2)
        text = t(
            lang,
            key,
            new=len(plan.new),
            updated=len(plan.date_changes),
            reactivated=plan.reactivated_total,
            deactivate=len(plan.deactivate),
            expected=plan.expected_active,
        )
        if plan.parse.needs_acknowledgement:
            text += "\n\n" + t(lang, "imp_ack_hidden")
        await show(query, text, b.as_markup())
        return
    if data.act == "apply" and plan.needs_confirmation:
        await query.answer(t(lang, "err_expired"), show_alert=True)  # must go through "ask"
        return
    await _apply(query, ctx, lang, plan)


async def _apply(query: CallbackQuery, ctx: AppContext, lang: str, plan: ImportPlan) -> None:
    await answer_cb(query, t(lang, "import_applying"))
    try:
        outcome = await ctx.importer.apply(plan.batch_id, query.from_user.id, plan.token)
    except ImportError_ as exc:
        await show(query, t(lang, f"import_err_{exc.code}"))
        return
    # The import is committed. A Telegram failure from here on must not look like a failed import.
    await report_after_commit(
        query,
        lang,
        t(
            lang,
            "import_done",
            added=outcome.added,
            updated=outcome.updated,
            reactivated=outcome.reactivated,
            deactivated=outcome.deactivated,
            active=outcome.active,
            inactive=outcome.inactive,
            backup=html.escape(outcome.backup_file or "—"),
        ),
    )
