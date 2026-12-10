"""Generate examples/sample_employees.xlsx — FICTIONAL data only.

Every name is invented (the surnames are deliberately artificial: Примеров, Образцова, Тестов…).
The file demonstrates the supported layout: 12 month sheets, a merged title row, the header row,
Excel dates and text dates, and extra columns that the bot ignores.

Usage:  python examples/make_sample.py
"""

from __future__ import annotations

import io
import random
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

MONTHS = [
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]  # fmt: skip
MONTH_GENITIVE = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]  # fmt: skip
SURNAMES_M = ["Примеров", "Тестов", "Шаблонов", "Макетов", "Образцов", "Демонстров"]
SURNAMES_F = ["Примерова", "Тестова", "Шаблонова", "Макетова", "Образцова", "Демонстрова"]
FIRST_M = ["Алишер", "Сардор", "Бекзод", "Иван", "Тимур", "Жасур"]
FIRST_F = ["Дилноза", "Нигора", "Анна", "Мадина", "Севара", "Ольга"]
PATRON_M = ["Примерович", "Тестович", "Образцович"]
PATRON_F = ["Примеровна", "Тестовна", "Образцовна"]
DAYS_IN_MONTH = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


def _name(rng: random.Random) -> str:
    if rng.random() < 0.5:
        return f"{rng.choice(SURNAMES_M)} {rng.choice(FIRST_M)} {rng.choice(PATRON_M)}"
    return f"{rng.choice(SURNAMES_F)} {rng.choice(FIRST_F)} {rng.choice(PATRON_F)}"


def build(seed: int = 2026) -> bytes:
    rng = random.Random(seed)
    used: set[str] = set()
    wb = Workbook()
    for index, month_name in enumerate(MONTHS):
        month = index + 1
        ws = wb.active if index == 0 else wb.create_sheet()
        assert ws is not None
        ws.title = month_name
        ws.append([f"Дни рождения сотрудников — {month_name} (ВЫМЫШЛЕННЫЕ ДАННЫЕ)"])
        ws.merge_cells("A1:E1")
        ws["A1"].font = Font(bold=True, size=13)
        ws["A1"].alignment = Alignment(horizontal="center")
        ws.append(["№", "ФИО", "Дата рождения", "Должность", "Примечание"])
        for cell in ws[2]:
            cell.font = Font(bold=True)
        days = sorted(rng.sample(range(1, DAYS_IN_MONTH[index] + 1), 3))
        for n, day in enumerate(days, 1):
            name = _name(rng)
            while name in used:
                name = _name(rng)
            used.add(name)
            style = (month + n) % 3
            birth: object
            if style == 0:
                birth = datetime(rng.randint(1975, 2000), month, min(day, 28))  # real Excel date
            elif style == 1:
                birth = f"{day:02d}.{month:02d}"  # text, no year
            else:
                birth = f"{day} {MONTH_GENITIVE[index]}"  # text with month word
            ws.append([n, name, birth, "Специалист", ""])
            if isinstance(birth, datetime):
                ws.cell(ws.max_row, 3).number_format = "DD.MM.YYYY"
        ws.column_dimensions["B"].width = 38
        ws.column_dimensions["C"].width = 16
        ws.column_dimensions["D"].width = 16
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


if __name__ == "__main__":
    target = Path(__file__).with_name("sample_employees.xlsx")
    target.write_bytes(build())
    print(f"written {target}")
