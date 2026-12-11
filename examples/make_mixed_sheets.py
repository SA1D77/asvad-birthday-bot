"""Synthetic workbook with the structure of the ASVAD HR file: one general list + 12 monthly sheets.

All names and dates are FICTIONAL (generated from small word lists). The structure mirrors the
real file: merged titles, header in row 4 (№, ФИО, год.рождения, месяц.рождения, Подразделение,
Должность, Номер Телефона), full birth dates under "год.рождения", genitive month names,
multiline names, Uzbek apostrophe variants and an empty April sheet.

Counts (acceptance criteria of v2.1.1, not business limits):
  general sheet "Лист1" 75 · monthly sheets 42 · in both 33 · general-only 42 · monthly-only 9 · union 84

Run ``python examples/make_mixed_sheets.py`` to (re)create ``examples/sample_mixed_sheets.xlsx``.
"""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

MONTHS_GENITIVE = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
MONTHLY_COUNTS = [3, 2, 4, 0, 4, 6, 3, 8, 2, 4, 4, 2]  # sum 42
HEADER = ["№", "ФИО", "год.рождения", "месяц.рождения", "Подразделение", "Должность", "Номер Телефона"]

_SURNAMES = [
    "Абдуллаев", "Каримов", "Тошпулатов", "Юсупов", "Рахимов", "Сафаров", "Норматов", "Qodirov",
    "Gʻofurov", "Oʻrinov", "Исмоилов", "Хасанов",
]  # fmt: skip
_NAMES = ["Даврон", "Азиз", "Шерзод", "Бобур", "Sardor", "Oʻtkir", "Жасур"]
_PATRONYMICS = ["Аминович", "Бахтиёрович", "Рустамович", "Gʻayratovich"]


def fictional_people() -> list[tuple[str, int, int, int]]:
    """84 unique fictional people: (full name, day, month, year)."""
    people: list[tuple[str, int, int, int]] = []
    monthly_months = [m for m, n in enumerate(MONTHLY_COUNTS, start=1) for _ in range(n)]
    i = 0
    while len(people) < 84:
        surname = _SURNAMES[i % len(_SURNAMES)]
        name = _NAMES[(i // len(_SURNAMES)) % len(_NAMES)]
        patronymic = _PATRONYMICS[(i // (len(_SURNAMES) * len(_NAMES))) % len(_PATRONYMICS)]
        idx = len(people)
        month = monthly_months[idx] if idx < 42 else (idx * 5) % 12 + 1
        day = (idx * 7) % 28 + 1
        year = 1965 + (idx * 3) % 36
        people.append((f"{surname} {name} {patronymic}", day, month, year))
        i += 1
    return people


def _variant(name: str, n: int) -> str:
    """How the same person may be typed differently in the general list."""
    if n % 5 == 0:
        surname, rest = name.split(" ", 1)
        return f"{surname}\n{rest}"  # line break inside the cell
    if n % 7 == 0:
        return "  " + name.replace(" ", "  ") + " "  # extra and non-breaking spaces
    return name.replace("ʻ", "'")  # ASCII apostrophe instead of the Uzbek ʻ


def _title_rows(ws, title: str) -> None:  # type: ignore[no-untyped-def]
    ws.append(["ООО «ASVAD LOGISTICS» (вымышленные данные)"])
    ws.merge_cells("A1:G1")
    ws.append([title])
    ws.merge_cells("A2:G2")
    ws.append([])
    ws.append(HEADER)


def _row(no: int, name: str, day: int, month: int, year: int) -> list[object]:
    birth = datetime(year, month, day)
    return [no, name, birth, MONTHS_GENITIVE[month - 1], "Отдел", "Специалист", "+000 00 000-00-00"]


def build() -> bytes:
    people = fictional_people()
    monthly_people = people[:42]
    general_people = people[:33] + people[42:]  # 33 in both + 42 general-only = 75
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Лист1"
    _title_rows(ws, "Список сотрудников")
    for no, (name, day, month, year) in enumerate(general_people, start=1):
        ws.append(_row(no, _variant(name, no), day, month, year))
    for month, title in enumerate(MONTHS_GENITIVE, start=1):
        sheet = wb.create_sheet(title)
        _title_rows(sheet, f"Дни рождения — {title}")
        members = [p for p in monthly_people if p[2] == month]
        for no, (name, day, m, year) in enumerate(members, start=1):
            sheet.append(_row(no, name, day, m, year))
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


if __name__ == "__main__":
    target = Path(__file__).with_name("sample_mixed_sheets.xlsx")
    target.write_bytes(build())
    print(f"written {target}")
