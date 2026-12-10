"""Employee export to .xlsx with spreadsheet formula-injection protection."""

from __future__ import annotations

import io

from openpyxl import Workbook
from openpyxl.styles import Font

from ..i18n import t
from ..models import Employee

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "|")


def safe_cell(value: object) -> object:
    """Neutralize values that a spreadsheet application could interpret as a formula."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def export_employees(employees: list[Employee], lang: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = t(lang, "export_sheet")[:31]
    headers = [t(lang, f"export_col_{c}") for c in ("name", "greeting", "day", "month", "active", "linked", "member")]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    yes, no = t(lang, "yes"), t(lang, "no")
    for e in employees:
        member = {"member": yes, "not_member": no}.get(e.membership_status or "", "—") if e.linked else "—"
        ws.append(
            [
                safe_cell(e.full_name),
                safe_cell(e.greeting_name),
                e.birth_day,
                e.birth_month,
                yes if e.is_active else no,
                yes if e.linked else no,
                member,
            ]
        )
    for col, width in zip("ABCDEFG", (40, 20, 8, 8, 10, 12, 12), strict=True):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
