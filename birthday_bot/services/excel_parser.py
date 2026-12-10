"""Safe, tolerant parser for HR employee spreadsheets (.xlsx).

Design notes
------------
* Only the full name and the day/month of birth are extracted. Department,
  position, region and phone columns are ignored entirely and never stored.
* The birth year is used only to validate the date and is then discarded.
* The archive is inspected *before* openpyxl touches it (ZIP-bomb, macro and
  structure checks). ``defusedxml`` is installed, so openpyxl parses XML safely.
* Values are read with ``data_only=True`` (cached values), formulas are never
  evaluated.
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


@dataclass(frozen=True)
class RowIssue:
    sheet: str
    row: int
    code: str
    name: str = ""


@dataclass
class ParseResult:
    records: list[ParsedRecord] = field(default_factory=list)
    errors: list[RowIssue] = field(default_factory=list)
    warnings: list[RowIssue] = field(default_factory=list)
    duplicates: list[RowIssue] = field(default_factory=list)
    conflicts: list[RowIssue] = field(default_factory=list)
    sheets_used: list[str] = field(default_factory=list)
    sheets_skipped: list[str] = field(default_factory=list)
    rows_seen: int = 0
    headings_skipped: int = 0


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


def parse_cell_date(value: Any, epoch: datetime, today: date) -> DateParts | None:
    """Interpret one cell as (part of) a date. Returns None for empty/unparseable cells."""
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
            return DateParts(None, int(value), None)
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


def _combine(cols: _Columns, values: list[Any], epoch: datetime, today: date) -> DateParts | None:
    def cell(i: int | None) -> Any:
        return values[i] if i is not None and i < len(values) else None

    birth = parse_cell_date(cell(cols.birth), epoch, today)
    month_part = parse_cell_date(cell(cols.month), epoch, today)
    year_part = parse_cell_date(cell(cols.year), epoch, today)
    explicit_day = _day_from_cell(cell(cols.day))

    if birth is None and month_part is None and explicit_day is None:
        return None
    day = month = year = None
    for part in (birth, month_part):
        if part is None:
            continue
        if part.day is not None and day is None:
            day = part.day
        if part.month is not None and month is None:
            month = part.month
        if part.year is not None and year is None:
            year = part.year
    if explicit_day is not None and day is None:
        day = explicit_day
    if year is None and year_part is not None and year_part.year is not None:
        year = year_part.year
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


def parse_workbook(data: bytes, *, max_bytes: int, today: date) -> ParseResult:
    inspect_archive(data, max_bytes)
    try:
        wb = load_workbook(io.BytesIO(data), read_only=False, data_only=True, keep_links=False, keep_vba=False)
    except SpreadsheetError:
        raise
    except Exception as exc:  # openpyxl raises many types for corrupt files
        raise SpreadsheetError("file_corrupt") from exc

    result = ParseResult()
    seen: dict[tuple[str, int, int], ParsedRecord] = {}
    by_name: dict[str, list[ParsedRecord]] = {}
    try:
        if len(wb.worksheets) > MAX_SHEETS:
            raise SpreadsheetError("file_too_many_sheets")
        for ws in wb.worksheets:
            if ws.sheet_state == "veryHidden":
                result.sheets_skipped.append(ws.title)
                continue
            if ws.max_row > MAX_ROWS_PER_SHEET:
                raise SpreadsheetError("file_too_many_rows")
            cols: _Columns | None = None
            header_values: list[str] = []
            sheet_month = _sheet_month(ws.title)
            for row_idx, raw in enumerate(ws.iter_rows(max_col=MAX_COLUMNS, values_only=True), start=1):
                values = list(raw)
                if cols is None:
                    if row_idx > HEADER_SCAN_ROWS:
                        break
                    cols = _detect_columns(_merged_header_values(ws, row_idx, values))
                    if cols is not None:
                        header_values = [_norm_header(v) for v in values]
                    continue
                if not any(v is not None and str(v).strip() for v in values):
                    continue
                result.rows_seen += 1
                if [_norm_header(v) for v in values] == header_values:
                    result.headings_skipped += 1  # repeated header row
                    continue
                _parse_row(ws.title, row_idx, values, cols, wb.epoch, today, sheet_month, result, seen, by_name)
                if len(seen) > MAX_RECORDS:
                    raise SpreadsheetError("file_too_many_rows")
            if cols is None:
                result.sheets_skipped.append(ws.title)
            else:
                result.sheets_used.append(ws.title)
                if ws.sheet_state == "hidden":
                    result.warnings.append(RowIssue(ws.title, 0, "sheet_hidden"))
    finally:
        wb.close()

    # Conflicts: same person name with different birthdays inside one file.
    conflicted: set[str] = set()
    for key, recs in by_name.items():
        if len({(r.month, r.day) for r in recs}) > 1:
            conflicted.add(key)
            for r in recs:
                result.conflicts.append(RowIssue(r.sheet, r.row, "conflict_dates", r.full_name))
    result.records = [r for r in seen.values() if r.name_key not in conflicted]
    return result


def _parse_row(
    sheet: str,
    row_idx: int,
    values: list[Any],
    cols: _Columns,
    epoch: datetime,
    today: date,
    sheet_month: int | None,
    result: ParseResult,
    seen: dict[tuple[str, int, int], ParsedRecord],
    by_name: dict[str, list[ParsedRecord]],
) -> None:
    raw_name = values[cols.name] if cols.name < len(values) else None
    display = normalize_display_name(raw_name)
    parts = _combine(cols, values, epoch, today)
    others = [v for i, v in enumerate(values) if i != cols.name and v is not None and str(v).strip()]

    if parts is None:
        if not display:
            return
        if not others and (len(display.split()) < 2 or _sheet_month(display) is not None or validate_name(display)):
            result.headings_skipped += 1  # section heading such as "Декабрь"
            return
        result.errors.append(RowIssue(sheet, row_idx, "date_missing", display[:60]))
        return
    if not display:
        result.errors.append(RowIssue(sheet, row_idx, "name_empty"))
        return
    name_error = validate_name(display)
    if name_error:
        result.errors.append(RowIssue(sheet, row_idx, name_error, display[:60]))
        return
    date_error = validate_date_parts(parts, today)
    if date_error:
        result.errors.append(RowIssue(sheet, row_idx, date_error, display[:60]))
        return
    assert parts.day is not None and parts.month is not None
    if len(display.split()) < 2:
        result.warnings.append(RowIssue(sheet, row_idx, "name_single_word", display[:60]))
    if sheet_month is not None and sheet_month != parts.month:
        result.warnings.append(RowIssue(sheet, row_idx, "sheet_month_mismatch", display[:60]))

    record = ParsedRecord(
        sheet=sheet,
        row=row_idx,
        full_name=display,
        name_key=name_key(display),
        greeting_name=derive_greeting_name(display)[:60],
        month=parts.month,
        day=parts.day,
    )
    identity = (record.name_key, record.month, record.day)
    if identity in seen:
        result.duplicates.append(RowIssue(sheet, row_idx, "duplicate", display[:60]))
        return
    seen[identity] = record
    by_name.setdefault(record.name_key, []).append(record)
