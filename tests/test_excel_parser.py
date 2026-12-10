import io
import zipfile
from datetime import date, datetime

import pytest

from birthday_bot.services.excel_parser import SpreadsheetError, parse_date_text, parse_workbook
from tests.conftest import make_workbook

TODAY = date(2026, 12, 10)
MAX = 5 * 1024 * 1024
HEADER = ["№", "ФИО", "год.рождения", "месяц.рождения", "Подразделение", "Должность", "Номер телефона"]


def parse(data: bytes):
    return parse_workbook(data, max_bytes=MAX, today=TODAY)


def test_multiple_month_sheets_with_title_rows_and_ignored_columns():
    data = make_workbook(
        {
            "Декабрь": [
                ["Личные данные сотрудников"],
                [],
                ["Декабрь"],
                HEADER,
                [1, "ПРИМЕРОВ ДАВРОН ТЕСТОВИЧ", "10.12.1990", "декабря", "Склад Ташкент", "Менеджер", "+998000000000"],
                [2, "Образцова Анна Тестовна", datetime(1985, 12, 31), "декабря", "Регион", "Бухгалтер", "123"],
            ],
            "Январь": [
                ["ФИО", "Дата рождения"],
                ["Tursunova Gulnoraʼ Olimovna", "05.01.1992"],
            ],
            "Сводка": [["Итого", 3]],
        }
    )
    result = parse(data)
    assert result.sheets_used == ["Декабрь", "Январь"]
    assert result.sheets_skipped == ["Сводка"]
    assert not result.errors
    names = {r.full_name: (r.day, r.month) for r in result.records}
    assert names["Примеров Даврон Тестович"] == (10, 12)  # ALL CAPS normalized
    assert names["Образцова Анна Тестовна"] == (31, 12)
    assert len(result.records) == 3
    blob = repr(result)
    for secret in ("+998000000000", "Склад Ташкент", "Менеджер", "Регион", "1990"):
        assert secret not in blob  # departments, phones, positions and years are never kept
    assert result.headings_skipped >= 0


def test_header_detection_with_merged_header_cells():
    data = make_workbook(
        {"Лист1": [["Список"], ["ФИО", "Дата рождения", None], ["Шаблонов Пётр", None, "01.02.1990"]]},
        merges={"Лист1": ["B2:C2"]},
    )
    result = parse(data)
    # merged header spans B:C - the first column of the span is used; value in C is not read
    assert result.sheets_used == ["Лист1"]


@pytest.mark.parametrize(
    "value,expected",
    [
        ("10.12.1990", (10, 12)),
        ("10/12/1990", (10, 12)),
        ("10-12-1990", (10, 12)),
        ("1990-12-10", (10, 12)),
        ("10.12.90", (10, 12)),
        ("10 декабря 1990", (10, 12)),
        ("10 dekabr 1990", (10, 12)),
        ("10-dekabr", (10, 12)),
        ("10.12", (10, 12)),
        (datetime(1990, 12, 10), (10, 12)),
        (33217, (10, 12)),  # Excel serial for 1990-12-10
    ],
)
def test_date_formats(value, expected):
    data = make_workbook({"S": [["ФИО", "Дата рождения"], ["Тестов Тест", value]]})
    result = parse(data)
    assert not result.errors, result.errors
    assert (result.records[0].day, result.records[0].month) == expected


def test_year_column_plus_month_column_with_day():
    data = make_workbook({"S": [["ФИО", "год.рождения", "месяц.рождения"], ["Тестов Тест", 1990, "10 декабря"]]})
    result = parse(data)
    assert (result.records[0].day, result.records[0].month) == (10, 12)


def test_year_and_month_without_day_is_an_error():
    data = make_workbook({"S": [["ФИО", "год.рождения", "месяц.рождения"], ["Тестов Тест", 1990, "декабря"]]})
    result = parse(data)
    assert not result.records
    assert result.errors[0].code == "date_incomplete"


@pytest.mark.parametrize(
    "value,code",
    [
        ("31.02.1990", "date_invalid"),
        ("10.12.2030", "date_out_of_range"),
        ("10.12.2020", "date_implausible_year"),
        ("abc", "date_incomplete"),
    ],
)
def test_invalid_dates(value, code):
    data = make_workbook({"S": [["ФИО", "Дата рождения"], ["Тестов Тест", value]]})
    result = parse(data)
    assert not result.records
    assert result.errors[0].code == code


def test_invalid_names():
    data = make_workbook({"S": [["ФИО", "Дата рождения"], ["Иван 2", "01.01.1990"], [None, "01.01.1990"]]})
    result = parse(data)
    assert {e.code for e in result.errors} == {"name_has_digits", "name_empty"}


def test_duplicates_are_merged_and_reported():
    rows = [["ФИО", "Дата рождения"], ["Тестов Тест", "01.01.1990"], ["  тестов   ТЕСТ ", "01.01.1990"]]
    result = parse(make_workbook({"A": rows, "B": [["ФИО", "Дата рождения"], ["Тестов Тест", "01.01.1990"]]}))
    assert len(result.records) == 1
    assert len(result.duplicates) == 2


def test_conflicting_records_excluded():
    rows = [
        ["ФИО", "Дата рождения"],
        ["Тестов Тест", "01.01.1990"],
        ["Тестов Тест", "02.01.1990"],
        ["Другой Человек", "03.03.1990"],
    ]
    result = parse(make_workbook({"A": rows}))
    assert [r.full_name for r in result.records] == ["Другой Человек"]
    assert len(result.conflicts) == 2


def test_sheet_month_mismatch_warning_and_repeated_header():
    rows = [
        ["ФИО", "Дата рождения"],
        ["Тестов Тест", "01.01.1990"],
        ["ФИО", "Дата рождения"],
        ["Второй Тест", "02.01.1990"],
    ]
    result = parse(make_workbook({"Декабрь": rows}))
    assert len(result.records) == 2
    assert {w.code for w in result.warnings} == {"sheet_month_mismatch"}


def test_rejects_non_xlsx_and_macro_and_zip_bomb():
    with pytest.raises(SpreadsheetError) as e:
        parse(b"not a zip")
    assert e.value.code == "file_not_xlsx"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<x/>")
        z.writestr("xl/workbook.xml", "<x/>")
        z.writestr("xl/vbaProject.bin", b"macro")
    with pytest.raises(SpreadsheetError) as e:
        parse(buf.getvalue())
    assert e.value.code == "file_has_macros"

    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<x/>")
        z.writestr("xl/workbook.xml", "<x/>")
        z.writestr("xl/worksheets/sheet1.xml", b"0" * (50 * 1024 * 1024))
    with pytest.raises(SpreadsheetError) as e:
        parse(bomb.getvalue())
    assert e.value.code == "file_suspicious"


def test_rejects_oversized_and_corrupt():
    with pytest.raises(SpreadsheetError) as e:
        parse_workbook(b"PK" + b"0" * 100, max_bytes=50, today=TODAY)
    assert e.value.code == "file_too_large"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "garbage")
        z.writestr("xl/workbook.xml", "garbage")
    with pytest.raises(SpreadsheetError) as e:
        parse(buf.getvalue())
    assert e.value.code == "file_corrupt"


def test_formulas_are_not_evaluated():
    data = make_workbook({"S": [["ФИО", "Дата рождения"], ['=HYPERLINK("http://x")', "01.01.1990"]]})
    result = parse(data)
    assert not result.records  # a formula is not a valid name


def test_parse_date_text_month_names():
    assert parse_date_text("5 марта", TODAY).month == 3
    assert parse_date_text("5 sentyabr 1990", TODAY).month == 9
    assert parse_date_text("ноябрь", TODAY).month == 11


@pytest.mark.parametrize(
    "headers",
    [
        ["Ф.И.Ш.", "Tugʻilgan sana"],
        ["F.I.Sh", "Дата рождения"],
        ["Ism sharif", "ДР"],
        ["Сотрудник", "День", "Месяц"],
    ],
)
def test_documented_header_variants_are_detected(headers):
    from birthday_bot.services.excel_parser import _detect_columns

    assert _detect_columns(headers) is not None
