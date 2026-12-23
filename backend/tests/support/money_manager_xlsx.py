"""Synthetic inputs and expected observations for the Money Manager XLSX profile."""

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import partial
from io import BytesIO
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

_APPROVED = (
    Path(__file__).resolve().parents[3]
    / "docs/examples/money_manager/money_manager_xlsx_v1.xlsx"
)
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RELATIONSHIPS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_ID = f"{{{_RELATIONSHIPS}}}id"
_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_CONTENT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_PRESERVE_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_WORKBOOK = "xl/workbook.xml"
_WORKBOOK_RELS = "xl/_rels/workbook.xml.rels"
_CONTENT_TYPES = "[Content_Types].xml"
_STYLES = "xl/styles.xml"
_UPLOAD_LIMIT = 10 * 1024**2
_SOURCE_ROW_LIMIT = 10_000
_FIELD_LIMIT = 8192
_COMMENT_LIMIT = 2000
_FUTURE_DATE_TEST_TODAY = date(2026, 10, 5)

Outcome = Literal["valid", "invalid", "empty", "warning"]


@dataclass(frozen=True)
class Diagnostic:
    reason: str
    action: str
    sheet: str | None = None
    row: int | None = None
    field: str | None = None
    side: Literal["outgoing", "incoming"] | None = None


@dataclass(frozen=True)
class WorkbookCase:
    """Expected upload or profile outcome before user decisions and Confirm."""

    factory: Callable[[], bytes]
    outcome: Outcome = "valid"
    diagnostic: Diagnostic | None = None
    today: date | None = None


def _required(parent: ET.Element, path: str) -> ET.Element:
    node = parent.find(path)
    if node is None:
        raise ValueError(f"Approved XLSX template is missing {path}")
    return node


def _sheet_part(index: int) -> str:
    return f"xl/worksheets/sheet{index}.xml"


class _Workbook:
    def __init__(self) -> None:
        with ZipFile(_APPROVED) as archive:
            self.parts = {name: archive.read(name) for name in archive.namelist()}
        self.edited: dict[str, ET.Element] = {}

    def xml(self, name: str) -> ET.Element:
        if name not in self.edited:
            self.edited[name] = ET.fromstring(self.parts[name])
        return self.edited[name]

    def sheets(self) -> ET.Element:
        return _required(self.xml(_WORKBOOK), f"{_MAIN}sheets")

    def rows(self, index: int) -> ET.Element:
        return _required(self.xml(_sheet_part(index)), f"{_MAIN}sheetData")

    def set_cell(self, index: int, ref: str, kind: str, value: str) -> ET.Element:
        number = ref.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        row = _required(self.rows(index), f"{_MAIN}row[@r='{number}']")
        cell = row.find(f"{_MAIN}c[@r='{ref}']")
        if cell is None:
            cell = ET.SubElement(row, f"{_MAIN}c", r=ref)
        del cell[:]
        cell.set("t", kind)
        if kind == "inlineStr":
            inline = ET.SubElement(cell, f"{_MAIN}is")
            _append_text(inline, value)
        else:
            ET.SubElement(cell, f"{_MAIN}v").text = value
        return cell

    def pack(self, *, stored_part: str | None = None) -> bytes:
        for name, root in self.edited.items():
            self.parts[name] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        buffer = BytesIO()
        with ZipFile(buffer, "w") as archive:
            for name, content in self.parts.items():
                # ZipInfo gives each part the same fixed DOS timestamp.
                info = ZipInfo(name)
                info.create_system = 0
                compression = ZIP_STORED if name == stored_part else ZIP_DEFLATED
                archive.writestr(info, content, compress_type=compression)
        return buffer.getvalue()


def _append_text(parent: ET.Element, value: str) -> None:
    node = ET.SubElement(parent, f"{_MAIN}t", {_PRESERVE_SPACE: "preserve"})
    node.text = value


def _generate(change: Callable[[_Workbook], None]) -> bytes:
    workbook = _Workbook()
    change(workbook)
    return workbook.pack()


def _variant(
    change: Callable[[_Workbook], None],
    *,
    outcome: Outcome = "valid",
    diagnostic: Diagnostic | None = None,
    today: date | None = None,
) -> WorkbookCase:
    return WorkbookCase(partial(_generate, change), outcome, diagnostic, today)


def _truncated_zip() -> bytes:
    # Drop the entire central directory and the end-of-central-directory record.
    data = _APPROVED.read_bytes()
    with ZipFile(BytesIO(data)) as archive:
        last = archive.infolist()[-1]
    return data[: last.header_offset]


def _reorder_sheets(workbook: _Workbook) -> None:
    sheets = workbook.sheets()
    sheets[:] = list(sheets)[::-1]


def _remove_transfer_sheet(workbook: _Workbook) -> None:
    sheets = workbook.sheets()
    sheet = sheets[2]
    relationships = workbook.xml(_WORKBOOK_RELS)
    relationship = _required(
        relationships, f"{_PACKAGE_REL}Relationship[@Id='{sheet.attrib[_REL_ID]}']"
    )
    target = relationship.attrib["Target"]
    types = workbook.xml(_CONTENT_TYPES)
    types.remove(_required(types, f"{_CONTENT}Override[@PartName='{target}']"))
    relationships.remove(relationship)
    sheets.remove(sheet)
    del workbook.parts[target.removeprefix("/")]


def _add_unknown_sheet(workbook: _Workbook) -> None:
    part = _sheet_part(4)
    link_id = "rIdSyntheticExtraSheet"
    ET.SubElement(
        workbook.sheets(),
        f"{_MAIN}sheet",
        {"name": "Архив", "sheetId": "4", _REL_ID: link_id},
    )
    ET.SubElement(
        workbook.xml(_WORKBOOK_RELS),
        f"{_PACKAGE_REL}Relationship",
        Id=link_id,
        Type=f"{_RELATIONSHIPS}/worksheet",
        Target=f"/{part}",
    )
    ET.SubElement(
        workbook.xml(_CONTENT_TYPES),
        f"{_CONTENT}Override",
        PartName=f"/{part}",
        ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
    )
    workbook.parts[part] = workbook.parts[_sheet_part(1)]


def _swap_headers(workbook: _Workbook) -> None:
    workbook.set_cell(1, "D2", "inlineStr", "Валюта счета")
    workbook.set_cell(1, "E2", "inlineStr", "Сумма в валюте счета")


def _late_invalid_headers(workbook: _Workbook) -> None:
    workbook.set_cell(3, "B2", "inlineStr", "Неверный заголовок")


def _hide_income_sheet(workbook: _Workbook) -> None:
    workbook.sheets()[1].set("state", "hidden")


def _remove_hidden_account(workbook: _Workbook) -> None:
    _hide_income_sheet(workbook)
    row = _required(workbook.rows(2), f"{_MAIN}row[@r='4']")
    row.remove(_required(row, f"{_MAIN}c[@r='C4']"))


def _move_row(row: ET.Element, number: int) -> None:
    old_number = row.attrib["r"]
    row.set("r", str(number))
    for cell in row:
        column = cell.attrib["r"].removesuffix(old_number)
        cell.set("r", f"{column}{number}")


def _insert_blank_row(workbook: _Workbook) -> None:
    rows = workbook.rows(1)
    for row in rows[3:]:
        _move_row(row, int(row.attrib["r"]) + 1)
    rows.insert(3, ET.Element(f"{_MAIN}row", r="4"))


def _add_styled_empty_cell(workbook: _Workbook) -> None:
    row = _required(workbook.rows(1), f"{_MAIN}row[@r='3']")
    ET.SubElement(row, f"{_MAIN}c", r="J3", s="2")


def _clear_records(workbook: _Workbook, *sheets: int) -> None:
    for index in sheets:
        rows = workbook.rows(index)
        del rows[2:]


def _formula_with_cached_amount(workbook: _Workbook) -> None:
    cell = workbook.set_cell(1, "D3", "n", "1000")
    formula = ET.Element(f"{_MAIN}f")
    formula.text = "500+500"
    cell.insert(0, formula)


def _different_operation_amount(workbook: _Workbook) -> None:
    workbook.set_cell(1, "F3", "n", "1000.01")
    workbook.set_cell(1, "G3", "inlineStr", "RUB")


def _invalid_transfer_currencies(workbook: _Workbook) -> None:
    workbook.set_cell(3, "E3", "inlineStr", "USD")
    workbook.set_cell(3, "G3", "inlineStr", "EUR")


def _exact_provenance(workbook: _Workbook) -> None:
    workbook.set_cell(1, "B4", "inlineStr", " Покупки ")
    workbook.set_cell(1, "C4", "inlineStr", " Демо: основной ")
    workbook.set_cell(1, "D4", "n", "9999999999999999.99")
    workbook.set_cell(1, "F4", "n", "9999999999999999.990")
    workbook.set_cell(1, "G4", "inlineStr", "RUB")
    workbook.set_cell(1, "H4", "inlineStr", " тег 1;тег 2 ")
    workbook.set_cell(1, "I4", "inlineStr", " Cafe\u0301\n== ")


def _switch_to_1904_epoch(workbook: _Workbook) -> None:
    properties = ET.Element(f"{_MAIN}workbookPr", date1904="1")
    workbook.xml(_WORKBOOK).insert(0, properties)
    _shift_dates(workbook, -1462)


def _shift_dates(workbook: _Workbook, days: int) -> None:
    for index in (1, 2, 3):
        for row in workbook.rows(index)[2:]:
            date_cell = _required(row, f"{_MAIN}c[@r='A{row.attrib['r']}']")
            value = _required(date_cell, f"{_MAIN}v")
            value.text = format(Decimal(value.text or "") + days, "f")


def _workbook_with_upload_size(size: int) -> bytes:
    workbook = _Workbook()
    # Store an XML part without compression so a legal trailing comment can
    # bring the archive to the exact byte count without changing cell content.
    padding = size - len(workbook.pack(stored_part=_STYLES))
    workbook.parts[_STYLES] += b"<!--" + b"x" * (padding - 7) + b"-->"
    return workbook.pack(stored_part=_STYLES)


def _repeat_rows(rows: ET.Element, count: int) -> None:
    template = rows[2]
    del rows[2:]
    for number in range(3, 3 + count):
        row = deepcopy(template)
        _move_row(row, number)
        rows.append(row)


def _many_source_rows(workbook: _Workbook, count: int) -> None:
    _hide_income_sheet(workbook)
    expenses = _SOURCE_ROW_LIMIT // 2
    _repeat_rows(workbook.rows(1), expenses)
    _repeat_rows(workbook.rows(2), count - expenses)
    _clear_records(workbook, 3)


def _many_transfer_rows(workbook: _Workbook) -> None:
    _clear_records(workbook, 1, 2)
    _repeat_rows(workbook.rows(3), _SOURCE_ROW_LIMIT)


def _sparse_row(workbook: _Workbook) -> None:
    _clear_records(workbook, 1, 2)
    _move_row(workbook.rows(3)[2], 10005)


def _long_text(length: int) -> str:
    return " \n" + "ё" * (length - 4) + "💳 "


def _set_rich_tags(workbook: _Workbook, length: int) -> None:
    value = _long_text(length)
    strings = workbook.xml("xl/sharedStrings.xml")
    workbook.set_cell(1, "H3", "s", str(len(strings)))
    item = ET.SubElement(strings, f"{_MAIN}si")
    for segment in (value[: length // 2], value[length // 2 :]):
        _append_text(ET.SubElement(item, f"{_MAIN}r"), segment)


def _set_long_comment(workbook: _Workbook, length: int) -> None:
    workbook.set_cell(1, "I3", "inlineStr", _long_text(length))


def _row_error(sheet: str, row: int, field: str, reason: str) -> Diagnostic:
    return Diagnostic(
        reason,
        "Исправьте запись в источнике и загрузите новую книгу.",
        sheet,
        row,
        field,
    )


def _cell_variant(
    sheet: int,
    ref: str,
    kind: str,
    value: str,
    *,
    outcome: Outcome = "valid",
    diagnostic: Diagnostic | None = None,
    today: date | None = None,
) -> WorkbookCase:
    def change(workbook: _Workbook) -> None:
        workbook.set_cell(sheet, ref, kind, value)

    return _variant(change, outcome=outcome, diagnostic=diagnostic, today=today)


def _expense_cell(
    ref: str,
    kind: str,
    value: str,
    *,
    field: str = "Сумма в валюте счета",
    reason: str | None = None,
    today: date | None = None,
) -> WorkbookCase:
    if reason is None:
        return _cell_variant(1, ref, kind, value, today=today)
    return _cell_variant(
        1,
        ref,
        kind,
        value,
        outcome="invalid",
        diagnostic=_row_error("Расходы", int(ref[1:]), field, reason),
        today=today,
    )


_REEXPORT = "Получите читаемую выгрузку Money Manager и загрузите её заново."
_FIX_STRUCTURE = "Исправьте структуру выгрузки и загрузите новую книгу."
_MONEY_ERRORS = {
    "fractional_kopeck": ("n", "1.231", "Сумма содержит доли копейки."),
    "zero_money": ("n", "-0.00", "Сумма должна быть больше нуля."),
    "negative_money": ("n", "-1.23", "Исходная сумма должна быть положительной."),
    "text_money": ("inlineStr", "1,23", "Сумма должна быть числом в ячейке Excel."),
    "nonfinite_money": ("n", "NaN", "Сумма должна быть конечным числом."),
    "money_overflow": (
        "n",
        "10000000000000000.00",
        "Сумма превышает допустимый диапазон.",
    ),
    "excel_error": ("e", "#VALUE!", "В ячейке указана ошибка Excel."),
}

CASES: Mapping[str, WorkbookCase] = MappingProxyType(
    {
        "approved": WorkbookCase(_APPROVED.read_bytes),
        "reordered_sheets": _variant(_reorder_sheets),
        "hidden_sheet": _variant(_hide_income_sheet),
        "blank_row": _variant(_insert_blank_row),
        "styled_empty_cell": _variant(_add_styled_empty_cell),
        "empty_sheet": _variant(lambda book: _clear_records(book, 3)),
        "truncated_zip": WorkbookCase(
            _truncated_zip, "invalid", Diagnostic("Книга XLSX повреждена.", _REEXPORT)
        ),
        "csv_disguised_as_xlsx": WorkbookCase(
            lambda: b"Date,Amount\n2026-10-01,10.00\n",
            "invalid",
            Diagnostic(
                "Загруженный файл имеет формат CSV. Нужна книга XLSX.", _REEXPORT
            ),
        ),
        "missing_sheet": _variant(
            _remove_transfer_sheet,
            outcome="invalid",
            diagnostic=Diagnostic("Отсутствует лист «Переводы».", _FIX_STRUCTURE),
        ),
        "extra_sheet": _variant(
            _add_unknown_sheet,
            outcome="invalid",
            diagnostic=Diagnostic(
                "Лист «Архив» не входит в профиль импорта.", _FIX_STRUCTURE
            ),
        ),
        "wrong_header_order": _variant(
            _swap_headers,
            outcome="invalid",
            diagnostic=Diagnostic(
                "Нарушен порядок заголовков листа «Расходы».", _FIX_STRUCTURE
            ),
        ),
        "late_invalid_headers": _variant(
            _late_invalid_headers,
            outcome="invalid",
            diagnostic=Diagnostic(
                "Неверный заголовок листа «Переводы».", _FIX_STRUCTURE
            ),
        ),
        "extra_column": _expense_cell(
            "J3",
            "inlineStr",
            "Неожиданное значение",
            field="Колонка J",
            reason="За пределами таблицы есть значение.",
        ),
        "empty_workbook": _variant(
            lambda book: _clear_records(book, 1, 2, 3),
            outcome="empty",
            diagnostic=Diagnostic(
                "Нет операций для импорта", "Загрузите книгу с операциями."
            ),
        ),
        "partial_hidden_row": _variant(
            _remove_hidden_account,
            outcome="invalid",
            diagnostic=_row_error("Доходы", 4, "Счет", "Укажите исходный счёт."),
        ),
        "formula_cached_value": _variant(
            _formula_with_cached_amount,
            outcome="invalid",
            diagnostic=_row_error(
                "Расходы",
                3,
                "Сумма в валюте счета",
                "В ячейке суммы находится формула. Укажите число.",
            ),
        ),
        "literal_equals_text": _expense_cell("I3", "inlineStr", "=1+1"),
        "trailing_money_zero": _expense_cell("D3", "n", "1.230"),
        "maximum_money": _expense_cell("D3", "n", "9999999999999999.99"),
        **{
            case_id: _expense_cell("D3", kind, value, reason=reason)
            for case_id, (kind, value, reason) in _MONEY_ERRORS.items()
        },
        "non_rub": _expense_cell(
            "E3",
            "inlineStr",
            "USD",
            field="Валюта счета",
            reason="Валюта счета должна быть RUB.",
        ),
        "partial_currency_pair": _expense_cell(
            "F3",
            "n",
            "1000",
            field="Валюта операции",
            reason="Для указанной дополнительной суммы нужна валюта операции.",
        ),
        "different_operation_amount": _variant(
            _different_operation_amount,
            outcome="invalid",
            diagnostic=_row_error(
                "Расходы",
                3,
                "Сумма операции в валюте операции",
                "Сумма операции отличается от суммы в валюте счета.",
            ),
        ),
        "exact_provenance": _variant(_exact_provenance),
        "multiple_row_errors": _variant(
            _invalid_transfer_currencies,
            outcome="invalid",
            diagnostic=Diagnostic(
                "Обе валюты перевода должны быть RUB.",
                "Исправьте обе валюты и загрузите новую книгу.",
                "Переводы",
                3,
                "Валюта исходящего счета",
                "outgoing",
            ),
        ),
        "date_system_1904": _variant(_switch_to_1904_epoch),
        "text_date": _expense_cell(
            "A4",
            "inlineStr",
            "03.10.2026 23:45",
            field="Дата и время",
            reason="Дата должна быть числовой датой Excel.",
        ),
        "fake_leap_day": _expense_cell(
            "A4",
            "n",
            "60",
            field="Дата и время",
            reason="29.02.1900 не является календарной датой.",
        ),
        "future_date": _expense_cell(
            "A4",
            "n",
            str((_FUTURE_DATE_TEST_TODAY - date(1899, 12, 30)).days + 1),
            field="Дата и время",
            reason="Дата операции позже сегодняшнего дня в Europe/Saratov.",
            today=_FUTURE_DATE_TEST_TODAY,
        ),
        "invalid_transfer_side": _cell_variant(
            3,
            "G3",
            "inlineStr",
            "USD",
            outcome="invalid",
            diagnostic=Diagnostic(
                "Валюта входящего счета должна быть RUB.",
                "Исправьте входящую сторону перевода и загрузите новую книгу.",
                "Переводы",
                3,
                "Валюта входящего счета",
                "incoming",
            ),
        ),
        "unequal_transfer": _cell_variant(
            3,
            "F3",
            "n",
            "999.99",
            outcome="warning",
            diagnostic=Diagnostic(
                "Суммы сторон различаются, поэтому их нельзя связать как собственный перевод.",
                "Проверьте назначение обоих движений. Исходные суммы сохраняются.",
                "Переводы",
                3,
                "Сумма во входящей валюте счета",
                "incoming",
            ),
        ),
        "upload_size_limit": WorkbookCase(
            partial(_workbook_with_upload_size, _UPLOAD_LIMIT)
        ),
        "upload_size_exceeded": WorkbookCase(
            partial(_workbook_with_upload_size, _UPLOAD_LIMIT + 1),
            "invalid",
            Diagnostic(
                "Размер книги превышает 10 MiB.",
                "Подготовьте XLSX размером до 10 MiB включительно.",
            ),
        ),
        "source_rows_limit": _variant(
            partial(_many_source_rows, count=_SOURCE_ROW_LIMIT)
        ),
        "source_rows_exceeded": _variant(
            partial(_many_source_rows, count=_SOURCE_ROW_LIMIT + 1),
            outcome="invalid",
            diagnostic=Diagnostic(
                "В книге больше 10 000 исходных записей.",
                "Подготовьте выгрузку с периодом, в котором не больше 10 000 записей.",
            ),
        ),
        "movement_count_limit": _variant(_many_transfer_rows),
        "sparse_row": _variant(_sparse_row),
        "field_length_limit": _variant(partial(_set_rich_tags, length=_FIELD_LIMIT)),
        "field_length_exceeded": _variant(
            partial(_set_rich_tags, length=_FIELD_LIMIT + 1),
            outcome="invalid",
            diagnostic=_row_error(
                "Расходы", 3, "Теги", "Значение поля длиннее 8 192 символов."
            ),
        ),
        "comment_length_limit": _variant(
            partial(_set_long_comment, length=_COMMENT_LIMIT)
        ),
        "comment_length_exceeded": _variant(
            partial(_set_long_comment, length=_COMMENT_LIMIT + 1),
            outcome="invalid",
            diagnostic=_row_error(
                "Расходы", 3, "Комментарий", "Комментарий длиннее 2 000 символов."
            ),
        ),
    }
)


def build_workbook(case_id: str) -> bytes:
    """Build only the named input, leaving the approved example untouched."""
    return CASES[case_id].factory()


def workbook_with_repeated_purchases() -> bytes:
    return _generate(lambda workbook: _repeat_rows(workbook.rows(1), 2))


def workbook_with_shifted_dates(days: int) -> bytes:
    return _generate(lambda workbook: _shift_dates(workbook, days))
