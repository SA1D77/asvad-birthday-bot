"""Safe, tolerant parser for HR employee spreadsheets (.xlsx).

Design notes
------------
* Only the full name and the day/month of birth are extracted. Department,
  position, region and phone columns are ignored entirely and never stored.
* The birth year is used only to validate the date and is then discarded.
* The archive is inspected *before* openpyxl touches it (ZIP-bomb, macro and
  structure checks). ``defusedxml`` is installed, so openpyxl parses XML safely.
* Values are read with ``data_only=True`` (cached values), formulas are never
  evaluated. A formula without a cached value reads as an empty cell, so it can never
  become employee data.

Two phases (v2.1.1)
-------------------
``analyze_workbook`` reads every worksheet *separately* and classifies it (monthly sheet,
general list, empty, unusable) together with its visibility, hidden rows and filters.
Nothing is combined at this stage. ``WorkbookAnalysis.select`` then builds the dataset from
exactly the worksheets the administrator chose: duplicates and conflicting dates are only
detected inside that selection, so a problem in an unselected sheet never blocks a valid one.
General employee lists and monthly sheets are never combined silently.

Visibility: hidden and "very hidden" worksheets and hidden rows (including rows hidden by a
saved Excel filter) are excluded unless the administrator explicitly includes them. Filter
*criteria* are never evaluated; when a sheet has an active filter but no saved hidden rows,
the visible row set cannot be determined reliably and the selection is flagged as uncertain.
"""

from __future__ import annotations

import calendar
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from openpyxl.worksheet.worksheet import Worksheet

from ..names import (
    _APOSTROPHES,
    derive_greeting_name,
    name_key,
    normalize_display_name,
    validate_name,
)

MAX_UNCOMPRESSED = 40 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_RATIO = 150
MAX_SHEETS = 60
MAX_ROWS_PER_SHEET = 20_000
MAX_COLUMNS = 60
MAX_RECORDS = 10_000
HEADER_SCAN_ROWS = 30


class SpreadsheetError(ValueError):
    """The file as a whole cannot be processed. ``code`` is an i18n key."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ParsedRecord:
    sheet: str
    row: int
    full_name: str
    name_key: str
    greeting_name: str
    month: int
    day: int
    hidden: bool = False

    @property
    def identity(self) -> tuple[str, int, int]:
        return (self.name_key, self.month, self.day)


@dataclass(frozen=True)
class RowIssue:
    sheet: str
    row: int
    code: str
    name: str = ""
    hidden: bool = False


@dataclass
class ParseResult:
    """The dataset of one explicit worksheet selection."""

    records: list[ParsedRecord] = field(default_factory=list)
    errors: list[RowIssue] = field(default_factory=list)
    warnings: list[RowIssue] = field(default_factory=list)
    duplicates: list[RowIssue] = field(default_factory=list)
    conflicts: list[RowIssue] = field(default_factory=list)
    sheets_used: list[str] = field(default_factory=list)
    sheets_skipped: list[str] = field(default_factory=list)
    rows_seen: int = 0
    headings_skipped: int = 0
    hidden_rows: int = 0  # data rows hidden in Excel inside the selected sheets
    hidden_included: bool = False
    filter_uncertain: bool = False  # an active filter whose visible rows cannot be determined
    per_sheet: list[tuple[str, int]] = field(default_factory=list)  # (sheet, unique valid records)
    source: str = "all"

    @property
    def valid_rows(self) -> int:
        return len(self.records) + len(self.duplicates) + sum(1 for c in self.conflicts if c.code == "conflict_dates")

    @property
    def needs_acknowledgement(self) -> bool:
        """Hidden data was included or visibility is uncertain: confirm explicitly."""
        return self.filter_uncertain or (self.hidden_included and self.hidden_rows > 0)


SHEET_MONTHLY = "monthly"
SHEET_GENERAL = "general"
SHEET_EMPTY = "empty"
SHEET_UNUSABLE = "unusable"


@dataclass
class SheetInfo:
    index: int
    title: str
    state: str  # "visible" | "hidden" | "veryHidden"
    kind: str
    month: int | None
    header_row: int | None = None
    records: list[ParsedRecord] = field(default_factory=list)
    errors: list[RowIssue] = field(default_factory=list)
    warnings: list[RowIssue] = field(default_factory=list)
    rows_seen: int = 0
    headings_skipped: int = 0
    hidden_rows: int = 0
    filter_active: bool = False
    filter_uncertain: bool = False

    @property
    def visible(self) -> bool:
        return self.state == "visible"

    @property
    def usable(self) -> bool:
        return self.kind in (SHEET_MONTHLY, SHEET_GENERAL)

    def unique_count(self, include_hidden: bool = False) -> int:
        return len({r.identity for r in self.records if include_hidden or not r.hidden})


@dataclass
class WorkbookAnalysis:
    sheets: list[SheetInfo] = field(default_factory=list)

    def _usable(self, include_hidden: bool) -> list[SheetInfo]:
        return [s for s in self.sheets if s.usable and (s.visible or include_hidden)]

    def monthly(self, include_hidden: bool = False) -> list[int]:
        return [s.index for s in self._usable(include_hidden) if s.kind == SHEET_MONTHLY]

    def general(self, include_hidden: bool = False) -> list[int]:
        return [s.index for s in self._usable(include_hidden) if s.kind == SHEET_GENERAL]

    def all_usable(self, include_hidden: bool = False) -> list[int]:
        return [s.index for s in self._usable(include_hidden)]

    @property
    def hidden_sheets(self) -> list[SheetInfo]:
        return [s for s in self.sheets if not s.visible and s.usable]

    @property
    def hidden_rows(self) -> int:
        return sum(s.hidden_rows for s in self.sheets if s.usable and s.visible)

    @property
    def has_hidden_data(self) -> bool:
        return bool(self.hidden_sheets) or self.hidden_rows > 0

    @property
    def filter_uncertain(self) -> bool:
        return any(s.filter_uncertain for s in self.sheets if s.usable)

    def recommended(self) -> str | None:
        """Suggested source: monthly sheets when the workbook has both kinds. Never auto-applied."""
        if self.monthly() and self.general():
            return "monthly"
        return None

    def select(
        self, indices: list[int] | tuple[int, ...], include_hidden: bool = False, source: str = "custom"
    ) -> ParseResult:
        """Build the dataset of exactly the chosen worksheets (workbook order)."""
        chosen = set(indices)
        result = ParseResult(hidden_included=include_hidden, source=source)
        seen: dict[tuple[str, int, int], ParsedRecord] = {}
        by_name: dict[str, list[ParsedRecord]] = {}
        for sheet in self.sheets:
            if sheet.index not in chosen or not sheet.usable or (not sheet.visible and not include_hidden):
                result.sheets_skipped.append(sheet.title)
                continue
            result.sheets_used.append(sheet.title)
            result.rows_seen += sheet.rows_seen
            result.headings_skipped += sheet.headings_skipped
            result.hidden_rows += sheet.hidden_rows
            result.filter_uncertain = result.filter_uncertain or sheet.filter_uncertain
            if not sheet.visible:
                result.warnings.append(RowIssue(sheet.title, 0, "sheet_hidden_included"))
            for issue in sheet.errors:
                if include_hidden or not issue.hidden:
                    result.errors.append(issue)
            for issue in sheet.warnings:
                if include_hidden or not issue.hidden:
                    result.warnings.append(issue)
            if sheet.filter_uncertain:
                result.warnings.append(RowIssue(sheet.title, 0, "filter_uncertain"))
            sheet_unique: set[tuple[str, int, int]] = set()
            for rec in sheet.records:
                if rec.hidden and not include_hidden:
                    continue
                sheet_unique.add(rec.identity)
                previous = seen.get(rec.identity)
                if previous is not None:
                    code = "duplicate" if previous.sheet == rec.sheet else "duplicate_other_sheet"
                    result.duplicates.append(RowIssue(rec.sheet, rec.row, code, rec.full_name[:60]))
                    continue
                seen[rec.identity] = rec
                by_name.setdefault(rec.name_key, []).append(rec)
            result.per_sheet.append((sheet.title, len(sheet_unique)))
        # Conflicts: the same normalized name with different birthdays inside this selection.
        conflicted: set[str] = set()
        for key, recs in by_name.items():
            if len({(r.month, r.day) for r in recs}) > 1:
                conflicted.add(key)
                for r in recs:
                    result.conflicts.append(RowIssue(r.sheet, r.row, "conflict_dates", r.full_name[:60]))
        result.records = [r for r in seen.values() if r.name_key not in conflicted]
        return result

    def select_source(self, source: str, include_hidden: bool = False) -> ParseResult:
        indices = {
            "monthly": self.monthly,
            "general": self.general,
            "all": self.all_usable,
        }[source](include_hidden)
        return self.select(indices, include_hidden, source)


# ---------------------------------------------------------------------------
# Month names (Russian, Uzbek Latin, Uzbek Cyrillic, English)
# ---------------------------------------------------------------------------
_MONTH_WORDS: dict[int, tuple[str, ...]] = {
    1: ("январь", "января", "янв", "yanvar", "январ", "january", "jan"),
    2: ("февраль", "февраля", "фев", "fevral", "феврал", "february", "feb"),
    3: ("март", "марта", "мар", "mart", "march"),
    4: ("апрель", "апреля", "апр", "aprel", "апрел", "april", "apr"),
    5: ("май", "мая", "may", "май"),
    6: ("июнь", "июня", "июн", "iyun", "june", "jun"),
    7: ("июль", "июля", "июл", "iyul", "july", "jul"),
    8: ("август", "августа", "авг", "avgust", "august", "aug"),
    9: ("сентябрь", "сентября", "сен", "сент", "sentabr", "sentyabr", "сентябр", "september", "sep", "sept"),
    10: ("октябрь", "октября", "окт", "oktabr", "oktyabr", "октябр", "october", "oct"),
    11: ("ноябрь", "ноября", "ноя", "noyabr", "ноябр", "november", "nov"),
    12: ("декабрь", "декабря", "дек", "dekabr", "декабр", "december", "dec"),
}
_MONTH_LOOKUP = {word: num for num, words in _MONTH_WORDS.items() for word in words}

_HDR_NAME = {
    "фио",
    "фиосотрудника",
    "фамилияимяотчество",
    "фамилияимя",
    "сотрудник",
    "сотрудники",
    "fullname",
    "name",
    "employee",
    "fio",
    "ismsharif",
    "ismifamiliyasi",
    "familiyaismisharif",
    "familiyaism",
    "xodim",
    "фиш",
    "fish",  # F.I.Sh. — Uzbek Latin abbreviation of "full name"
}
_HDR_BIRTH_PREFIXES = ("датарожд", "годрожд", "деньрожд", "tugilgansana", "tugilgankun", "dateofbirth", "birthdate")
_HDR_BIRTH = {"др", "birthday", "dob", "tugilgan", "датар"}
_HDR_MONTH = {"месяцрождения", "месяц", "month", "birthmonth", "oy", "tugilganoy", "месяцрожд"}
_HDR_DAY = {"день", "число", "day", "kun", "деньмесяца"}
_HDR_YEAR = {"год", "year", "yil", "tugilganyil", "годрождениягггг"}
_APOS_CHARS = set(_APOSTROPHES)


def _norm_header(value: Any) -> str:
    text = str(value or "").casefold().replace("ё", "е")
    return "".join(ch for ch in text if ch.isalpha() and ch not in _APOS_CHARS and ch not in "ʻʼ")


@dataclass(frozen=True)
class _Columns:
    name: int
    birth: int | None
    month: int | None
    day: int | None
    year: int | None


def _detect_columns(values: list[Any]) -> _Columns | None:
    headers = [_norm_header(v) for v in values]
    name = birth = month = day = year = None
    for i, h in enumerate(headers):
        if not h:
            continue
        if name is None and (h in _HDR_NAME or h.startswith("фио")):
            name = i
        elif birth is None and (h in _HDR_BIRTH or h.startswith(_HDR_BIRTH_PREFIXES)):
            birth = i
        elif month is None and (h in _HDR_MONTH or h.startswith("месяцрожд")):
            month = i
        elif day is None and h in _HDR_DAY:
            day = i
        elif year is None and h in _HDR_YEAR:
            year = i
    if name is None or (birth is None and month is None):
        return None
    return _Columns(name, birth, month, day, year)


# ---------------------------------------------------------------------------
# Date parsing
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DateParts:
    day: int | None
    month: int | None
    year: int | None


_NUMERIC_DMY = re.compile(r"^(\d{1,2})\s*[./\-\\ ]\s*(\d{1,2})(?:\s*[./\-\\ ]\s*(\d{2}|\d{4}))?$")
_NUMERIC_YMD = re.compile(r"^(\d{4})\s*[./\-]\s*(\d{1,2})\s*[./\-]\s*(\d{1,2})(?:[ t]\d{1,2}:\d{2}(?::\d{2})?)?$")
_WORDY = re.compile(r"^(\d{1,2})\s*[-.\s]?\s*([^\W\d_]+)\.?\s*[,.\-]?\s*(\d{4})?$")
_YEAR_ONLY = re.compile(r"^(\d{4})$")


def _expand_year(two_digit: int, today: date) -> int:
    return 2000 + two_digit if two_digit <= today.year % 100 else 1900 + two_digit


def _clean_text_date(text: str) -> str:
    text = text.strip().casefold()
    text = re.sub(r"\s*(г\.?|года|год|yil|y\.|йил)\s*$", "", text)
    for ch in _APOSTROPHES:
        text = text.replace(ch, "")
    return " ".join(text.split())


def parse_date_text(text: str, today: date) -> DateParts | None:
    text = _clean_text_date(text)
    if not text:
        return None
    if m := _NUMERIC_YMD.match(text):
        return DateParts(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    if m := _NUMERIC_DMY.match(text):
        year_raw = m.group(3)
        year = None
        if year_raw:
            year = int(year_raw) if len(year_raw) == 4 else _expand_year(int(year_raw), today)
        return DateParts(int(m.group(1)), int(m.group(2)), year)
    if m := _WORDY.match(text):
        month = _MONTH_LOOKUP.get(m.group(2))
        if month is None:
            return None
        return DateParts(int(m.group(1)), month, int(m.group(3)) if m.group(3) else None)
    if m := _YEAR_ONLY.match(text):
        return DateParts(None, None, int(m.group(1)))
    month = _MONTH_LOOKUP.get(text.rstrip("."))
    if month:
        return DateParts(None, month, None)
    return None


AMBIGUOUS = DateParts(None, None, None)


def parse_cell_date(value: Any, epoch: datetime, today: date, role: str = "any") -> DateParts | None:
    """Interpret one cell as (part of) a date. Returns None for empty cells.

    ``role`` is the column the cell comes from ("birth", "month", "year" or "any"). A bare small
    number in a full birth-date column could be a day or a month, so it is rejected there.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return DateParts(value.day, value.month, value.year)
    if isinstance(value, date):
        return DateParts(value.day, value.month, value.year)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if float(value).is_integer() and 1900 <= value <= today.year:
            return DateParts(None, None, int(value))
        if float(value).is_integer() and 1 <= value <= 12:
            return DateParts(None, int(value), None) if role != "birth" else AMBIGUOUS
        if 3000 < value < 80_000:
            converted = from_excel(value, epoch)
            if isinstance(converted, datetime):
                return DateParts(converted.day, converted.month, converted.year)
        return DateParts(None, None, None)  # numeric but meaningless -> invalid
    if isinstance(value, str):
        parts = parse_date_text(value, today)
        return parts if parts is not None else DateParts(None, None, None)
    return DateParts(None, None, None)


def _day_from_cell(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value).is_integer():
        return int(value) if 1 <= value <= 31 else None
    if isinstance(value, str) and value.strip().isdigit():
        n = int(value.strip())
        return n if 1 <= n <= 31 else None
    return None


class DateConflict(ValueError):
    """Two columns disagree about the same date component (never silently resolved)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _merge_component(current: int | None, new: int | None, code: str) -> int | None:
    if new is None:
        return current
    if current is not None and current != new:
        raise DateConflict(code)
    return new


def _combine(cols: _Columns, values: list[Any], epoch: datetime, today: date) -> DateParts | None:
    """Combine the date columns of one row. Raises ``DateConflict`` on contradictions."""

    def cell(i: int | None) -> Any:
        return values[i] if i is not None and i < len(values) else None

    birth = parse_cell_date(cell(cols.birth), epoch, today, "birth")
    month_part = parse_cell_date(cell(cols.month), epoch, today, "month")
    year_part = parse_cell_date(cell(cols.year), epoch, today, "year")
    explicit_day = _day_from_cell(cell(cols.day))

    if birth is None and month_part is None and explicit_day is None:
        return None
    day = month = year = None
    for part in (birth, month_part):
        if part is None:
            continue
        day = _merge_component(day, part.day, "date_day_conflict")
        month = _merge_component(month, part.month, "date_month_conflict")
        year = _merge_component(year, part.year, "date_year_conflict")
    day = _merge_component(day, explicit_day, "date_day_conflict")
    if year_part is not None:
        year = _merge_component(year, year_part.year, "date_year_conflict")
    return DateParts(day, month, year)


def validate_date_parts(parts: DateParts, today: date) -> str | None:
    if parts.day is None or parts.month is None:
        return "date_incomplete"
    if not 1 <= parts.month <= 12:
        return "date_invalid"
    leap_probe = parts.year if parts.year is not None else 2000
    if not 1 <= parts.day <= calendar.monthrange(leap_probe, parts.month)[1]:
        return "date_invalid"
    if parts.year is not None:
        if parts.year < 1900 or date(parts.year, parts.month, parts.day) > today:
            return "date_out_of_range"
        age = today.year - parts.year
        if age < 14 or age > 100:
            return "date_implausible_year"
    return None


# ---------------------------------------------------------------------------
# Archive inspection and workbook parsing
# ---------------------------------------------------------------------------
def inspect_archive(data: bytes, max_bytes: int) -> None:
    if len(data) > max_bytes:
        raise SpreadsheetError("file_too_large")
    if not data.startswith(b"PK"):
        raise SpreadsheetError("file_not_xlsx")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            names = {i.filename for i in infos}
            if len(infos) > MAX_ENTRIES:
                raise SpreadsheetError("file_suspicious")
            total = 0
            for info in infos:
                total += info.file_size
                if info.file_size > 1024 * 1024 and info.file_size > MAX_RATIO * max(info.compress_size, 1):
                    raise SpreadsheetError("file_suspicious")
            if total > MAX_UNCOMPRESSED:
                raise SpreadsheetError("file_suspicious")
            if "[Content_Types].xml" not in names or "xl/workbook.xml" not in names:
                raise SpreadsheetError("file_not_xlsx")
            if any(n.lower().endswith("vbaproject.bin") for n in names):
                raise SpreadsheetError("file_has_macros")
    except zipfile.BadZipFile as exc:
        raise SpreadsheetError("file_not_xlsx") from exc


def _merged_header_values(ws: Worksheet, row_idx: int, values: list[Any]) -> list[Any]:
    """Fill merged header cells so a header spanning several columns is recognised."""
    filled = list(values)
    for rng in ws.merged_cells.ranges:
        if rng.min_row <= row_idx <= rng.max_row:
            top_left = ws.cell(row=rng.min_row, column=rng.min_col).value
            for col in range(rng.min_col, min(rng.max_col, MAX_COLUMNS) + 1):
                if col - 1 < len(filled) and filled[col - 1] is None:
                    filled[col - 1] = top_left
    return filled


def _sheet_month(title: str) -> int | None:
    text = _clean_text_date(title)
    for token in re.split(r"[^\w]+", text):
        if token in _MONTH_LOOKUP:
            return _MONTH_LOOKUP[token]
    return None


_FOOTER_WORDS = {"итого", "итог", "всего", "total", "jami", "жами", "примечание", "izoh"}


def _sheet_has_content(ws: Worksheet) -> bool:
    for raw in ws.iter_rows(max_col=MAX_COLUMNS, values_only=True):
        if any(v is not None and str(v).strip() for v in raw):
            return True
    return False


def _hidden_rows(ws: Worksheet) -> set[int]:
    return {idx for idx, dim in ws.row_dimensions.items() if getattr(dim, "hidden", False)}


def _filter_state(ws: Worksheet, hidden: set[int]) -> tuple[bool, bool]:
    """(filter_active, filter_uncertain). Criteria are never evaluated, only saved row visibility."""
    auto = ws.auto_filter
    if not auto or not auto.ref or not auto.filterColumn:
        return False, False
    try:
        from openpyxl.utils.cell import range_boundaries

        _, min_row, _, max_row = range_boundaries(auto.ref)
    except (ValueError, TypeError):
        return True, True
    inside = [r for r in hidden if (min_row or 0) < r <= (max_row or r)]
    return True, not inside


def analyze_workbook(data: bytes, *, max_bytes: int, today: date) -> WorkbookAnalysis:
    """Read every worksheet separately. Nothing is combined here (see ``WorkbookAnalysis.select``)."""
    inspect_archive(data, max_bytes)
    try:
        wb = load_workbook(io.BytesIO(data), read_only=False, data_only=True, keep_links=False, keep_vba=False)
    except SpreadsheetError:
        raise
    except Exception as exc:  # openpyxl raises many types for corrupt files
        raise SpreadsheetError("file_corrupt") from exc

    analysis = WorkbookAnalysis()
    total_records = 0
    try:
        if len(wb.worksheets) > MAX_SHEETS:
            raise SpreadsheetError("file_too_many_sheets")
        for index, ws in enumerate(wb.worksheets):
            if ws.max_row > MAX_ROWS_PER_SHEET:
                raise SpreadsheetError("file_too_many_rows")
            state = ws.sheet_state if ws.sheet_state in ("hidden", "veryHidden") else "visible"
            sheet = SheetInfo(
                index=index, title=ws.title, state=state, kind=SHEET_UNUSABLE, month=_sheet_month(ws.title)
            )
            analysis.sheets.append(sheet)
            hidden = _hidden_rows(ws)
            sheet.filter_active, sheet.filter_uncertain = _filter_state(ws, hidden)
            cols: _Columns | None = None
            header_values: list[str] = []
            for row_idx, raw in enumerate(ws.iter_rows(max_col=MAX_COLUMNS, values_only=True), start=1):
                values = list(raw)
                if cols is None:
                    if row_idx > HEADER_SCAN_ROWS:
                        break
                    cols = _detect_columns(_merged_header_values(ws, row_idx, values))
                    if cols is not None:
                        sheet.header_row = row_idx
                        header_values = [_norm_header(v) for v in values]
                    continue
                if not any(v is not None and str(v).strip() for v in values):
                    continue
                if [_norm_header(v) for v in values] == header_values:
                    sheet.headings_skipped += 1  # repeated header row
                    continue
                row_hidden = row_idx in hidden
                sheet.rows_seen += 1
                if row_hidden:
                    sheet.hidden_rows += 1
                _parse_row(sheet, row_idx, values, cols, wb.epoch, today, row_hidden)
                if total_records + len(sheet.records) > MAX_RECORDS:
                    raise SpreadsheetError("file_too_many_rows")
            total_records += len(sheet.records)
            if cols is not None:
                sheet.kind = SHEET_MONTHLY if sheet.month is not None else SHEET_GENERAL
            elif not _sheet_has_content(ws):
                # An empty monthly sheet (e.g. nobody born in April) is valid, not corrupt.
                sheet.kind = SHEET_MONTHLY if sheet.month is not None else SHEET_EMPTY
            else:
                sheet.kind = SHEET_UNUSABLE
    finally:
        wb.close()
    return analysis


def parse_workbook(data: bytes, *, max_bytes: int, today: date) -> ParseResult:
    """All visible usable worksheets combined (used where no explicit choice exists)."""
    return analyze_workbook(data, max_bytes=max_bytes, today=today).select_source("all")


def _parse_row(
    sheet: SheetInfo,
    row_idx: int,
    values: list[Any],
    cols: _Columns,
    epoch: datetime,
    today: date,
    hidden: bool,
) -> None:
    title = sheet.title
    raw_name = values[cols.name] if cols.name < len(values) else None
    display = normalize_display_name(raw_name)
    others = [v for i, v in enumerate(values) if i != cols.name and v is not None and str(v).strip()]

    def error(code: str, name: str = "") -> None:
        sheet.errors.append(RowIssue(title, row_idx, code, name[:60], hidden))

    try:
        parts = _combine(cols, values, epoch, today)
    except DateConflict as exc:
        if display:
            error(exc.code, display)
        return
    if parts is None:
        if not display:
            return
        first_word = display.split()[0].casefold().strip(":")
        if first_word in _FOOTER_WORDS:
            sheet.headings_skipped += 1  # totals / footnotes
            return
        if not others and (len(display.split()) < 2 or _sheet_month(display) is not None or validate_name(display)):
            sheet.headings_skipped += 1  # section heading such as "Декабрь"
            return
        error("date_missing", display)
        return
    if not display:
        error("name_empty")
        return
    if display.split()[0].casefold().strip(":") in _FOOTER_WORDS:
        sheet.headings_skipped += 1
        return
    name_error = validate_name(display)
    if name_error:
        error(name_error, display)
        return
    date_error = validate_date_parts(parts, today)
    if date_error:
        error(date_error, display)
        return
    assert parts.day is not None and parts.month is not None
    if len(display.split()) < 2:
        sheet.warnings.append(RowIssue(title, row_idx, "name_single_word", display[:60], hidden))
    if sheet.month is not None and sheet.month != parts.month:
        # Flagged, never silently "corrected": the date in the row is kept as written.
        sheet.warnings.append(RowIssue(title, row_idx, "sheet_month_mismatch", display[:60], hidden))
    sheet.records.append(
        ParsedRecord(
            sheet=title,
            row=row_idx,
            full_name=display,
            name_key=name_key(display),
            greeting_name=derive_greeting_name(display)[:60],
            month=parts.month,
            day=parts.day,
            hidden=hidden,
        )
    )
