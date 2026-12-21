"""Parse Money Manager XLSX source records without deciding their financial meaning."""

import re
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from xml.etree.ElementTree import Element
from xml.parsers.expat import ExpatError, errors
from zipfile import BadZipFile, ZipFile

from financeiq.modules.imports.limits import WORKBOOK_MAX_SOURCE_ROWS
from financeiq.modules.imports.xlsx_package import (
    OFFICE_RELS,
    WORKBOOK_XML_TYPE,
    InvalidWorkbook,
    XlsxPackage,
    check_input,
    reject,
)
from financeiq.modules.imports.xlsx_types import (
    IssueCode,
    OrdinaryRow,
    ParserIssue,
    SheetName,
    Side,
    TransferRow,
    WorkbookEvent,
    WorkbookMetadata,
    WorkbookRow,
    WorkbookSummary,
)
from financeiq.shared.money import (
    StoredMoneyPrecisionError,
    StoredMoneyRangeError,
    validate_stored_money,
)

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_FORMAT = "application/vnd.openxmlformats-officedocument.spreadsheetml."
_REL_ID = "{" + OFFICE_RELS + "}id"
_MAX_FIELD = 8192
_MAX_COMMENT = 2000
_EXCEL_ROWS = 1_048_576
_EXCEL_COLUMNS = 16_384
_CELL_REF = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")
_ROW_NUMBER = re.compile(r"[1-9][0-9]{0,6}")
_INDEX = re.compile(r"[0-9]{1,10}")
_ESCAPE = re.compile(r"_x([0-9a-fA-F]{4})_")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_EPOCH_1900 = date(1899, 12, 31).toordinal()
_EPOCH_1904 = date(1904, 1, 1).toordinal()
_ORDINARY_HEADERS = (
    "Дата и время",
    "Категория",
    "Счет",
    "Сумма в валюте счета",
    "Валюта счета",
    "Сумма операции в валюте операции",
    "Валюта операции",
    "Теги",
    "Комментарий",
)
_TRANSFER_HEADERS = (
    "Дата и время",
    "Исходящий счет",
    "Входящий счет",
    "Сумма в исходящей валюте счета",
    "Валюта исходящего счета",
    "Сумма во входящей валюте счета",
    "Валюта входящего счета",
    "Комментарий",
)
_HEADERS: dict[SheetName, tuple[str, ...]] = {
    "Расходы": _ORDINARY_HEADERS,
    "Доходы": _ORDINARY_HEADERS,
    "Переводы": _TRANSFER_HEADERS,
}
_TRANSFER_SIDES: dict[int, Side] = {
    1: "outgoing",
    2: "incoming",
    3: "outgoing",
    4: "outgoing",
    5: "incoming",
    6: "incoming",
}


@dataclass(frozen=True, slots=True)
class _Cell:
    kind: Literal["text", "number", "invalid"]
    value: str | None = None
    issue: IssueCode | None = None


def _string(node: Element) -> _Cell | None:
    parts = []
    length = 0
    runs = node.findall(f"{_MAIN}r/{_MAIN}t")
    plain = node.findall(_MAIN + "t")
    if len(plain) > 1 or (plain and runs):
        return _Cell("invalid", issue=IssueCode.TEXT)
    for text in plain or runs:
        if len(text):
            return _Cell("invalid", issue=IssueCode.TEXT)
        value = _ESCAPE.sub(lambda match: chr(int(match[1], 16)), text.text or "")
        length += len(value)
        # An escaped supplementary character may span two UTF-16 code units.
        if length > _MAX_FIELD * 2:
            return _Cell("invalid", issue=IssueCode.FIELD_LENGTH)
        parts.append(value)
    if not length:
        return None
    value = "".join(parts)
    if any("\ud800" <= char <= "\udfff" for char in value):
        try:
            value = value.encode("utf-16-le", "surrogatepass").decode("utf-16-le")
        except UnicodeError:
            return _Cell("invalid", issue=IssueCode.TEXT)
    return _text_cell(value)


def _text_cell(value: str) -> _Cell | None:
    if len(value) > _MAX_FIELD:
        return _Cell("invalid", issue=IssueCode.FIELD_LENGTH)
    if "\x00" in value:
        return _Cell("invalid", issue=IssueCode.TEXT)
    return _Cell("text", value) if value else None


def _cell(node: Element, strings: list[_Cell | None]) -> _Cell | None:
    kind = node.attrib.get("t", "n")
    if node.find(_MAIN + "f") is not None:
        return _Cell("invalid", issue=IssueCode.FORMULA)
    values, inlines = node.findall(_MAIN + "v"), node.findall(_MAIN + "is")
    if len(values) + len(inlines) > 1 or (values and len(values[0])):
        return _Cell("invalid")
    value = (values[0].text or "") if values else ""
    if not value and not inlines:
        return None
    if kind == "e":
        return _Cell("invalid", issue=IssueCode.EXCEL_ERROR)
    if len(value) > _MAX_FIELD:
        return _Cell("invalid", issue=IssueCode.FIELD_LENGTH)
    if inlines:
        return _string(inlines[0]) if kind == "inlineStr" else _Cell("invalid")
    if kind == "s":
        if _INDEX.fullmatch(value) and int(value) < len(strings):
            return strings[int(value)]
        return _Cell("invalid")
    if kind == "str":
        return _text_cell(value)
    if kind == "n":
        return _Cell("number", value)
    return _Cell("invalid", value or None)


def _column_name(number: int) -> str:
    name = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _row_cells(
    node: Element, number: int, strings: list[_Cell | None]
) -> dict[int, _Cell]:
    cells: dict[int, _Cell] = {}
    previous = 0
    for cell_node in node.iterfind(_MAIN + "c"):
        ref = cell_node.attrib.get("r")
        column = previous + 1
        if ref is not None:
            match = _CELL_REF.fullmatch(ref)
            if match is None or int(match[2]) != number:
                reject(IssueCode.COORDINATE)
            column = 0
            for char in match[1]:
                column = column * 26 + ord(char) - 64
        if not previous < column <= _EXCEL_COLUMNS:
            reject(IssueCode.COORDINATE)
        previous = column
        cell = _cell(cell_node, strings)
        if cell is not None:
            cells[column - 1] = cell
    return cells


def _decimal(value: str) -> Decimal:
    if not _NUMBER.fullmatch(value):
        raise ValueError
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ValueError from None


def _excel_day(value: Decimal, epoch_1904: bool) -> date:
    if epoch_1904:
        return date.fromordinal(_EPOCH_1904 + int(value))
    serial = int(value)
    return date.fromordinal(_EPOCH_1900 + serial - (serial > 60))


class _RowValidation:
    def __init__(self, sheet: SheetName, number: int, cells: dict[int, _Cell]) -> None:
        self.sheet = sheet
        self.number = number
        self.cells = cells
        self.headers = _HEADERS[sheet]
        self.issues: list[ParserIssue] = []

    def issue(self, column: int, code: IssueCode) -> None:
        field = (
            self.headers[column]
            if column < len(self.headers)
            else f"Колонка {_column_name(column + 1)}"
        )
        self.issues.append(
            ParserIssue(
                code=code,
                sheet=self.sheet,
                row=self.number,
                field=field,
                side=_TRANSFER_SIDES.get(column) if self.sheet == "Переводы" else None,
            )
        )

    def value(
        self,
        column: int,
        kind: Literal["text", "number"],
        type_code: IssueCode,
        *,
        required: bool = True,
    ) -> str | None:
        cell = self.cells.get(column)
        if cell is None:
            if required:
                self.issue(column, IssueCode.REQUIRED)
            return None
        if cell.kind != kind:
            self.issue(column, cell.issue or type_code)
            return None
        return cell.value

    def text(self, column: int, *, required: bool = True) -> str | None:
        return self.value(column, "text", IssueCode.TEXT, required=required)

    def currency(self, column: int, *, required: bool = True) -> Literal["RUB"] | None:
        value = self.value(column, "text", IssueCode.CURRENCY, required=required)
        if value == "RUB":
            return "RUB"
        if value is not None:
            self.issue(column, IssueCode.CURRENCY)
        return None

    def comment(self, column: int) -> str | None:
        value = self.text(column, required=False)
        if value is not None and len(value) > _MAX_COMMENT:
            self.issue(column, IssueCode.COMMENT_LENGTH)
        return value

    def amount(self, column: int, *, required: bool = True) -> Decimal | None:
        value = self.value(column, "number", IssueCode.MONEY, required=required)
        if value is None:
            return None
        try:
            amount = validate_stored_money(_decimal(value))
        except StoredMoneyRangeError:
            self.issue(column, IssueCode.MONEY_RANGE)
        except StoredMoneyPrecisionError:
            self.issue(column, IssueCode.MONEY_PRECISION)
        except ValueError:
            self.issue(column, IssueCode.MONEY)
        else:
            if amount > 0:
                return amount
            self.issue(column, IssueCode.POSITIVE)
        return None

    def source_date(
        self, *, today: date, epoch_1904: bool
    ) -> tuple[date, Decimal] | None:
        value = self.value(0, "number", IssueCode.DATE)
        if value is None:
            return None
        try:
            serial = _decimal(value)
            if not (0 if epoch_1904 else 1) <= serial <= date.max.toordinal():
                raise ValueError
            if not epoch_1904 and 60 <= serial < 61:
                self.issue(0, IssueCode.LEAP_DAY)
                return None
            day = _excel_day(serial, epoch_1904)
        except ValueError:
            self.issue(0, IssueCode.DATE)
        else:
            if day <= today:
                return day, serial
            self.issue(0, IssueCode.FUTURE_DATE)
        return None

    def ordinary(self, source_date: tuple[date, Decimal] | None) -> OrdinaryRow | None:
        category = self.text(1, required=False)
        account = self.text(2)
        amount = self.amount(3)
        currency = self.currency(4)
        operation_amount = self.amount(5, required=False)
        operation_currency = self.currency(6, required=False)
        tags = self.text(7, required=False)
        comment = self.comment(8)
        if (5 in self.cells) != (6 in self.cells):
            self.issue(6 if 5 in self.cells else 5, IssueCode.OPERATION_PAIR)
        if (
            operation_amount is not None
            and amount is not None
            and operation_amount != amount
        ):
            self.issue(5, IssueCode.OPERATION_AMOUNT)
        if (
            self.issues
            or source_date is None
            or account is None
            or amount is None
            or currency is None
        ):
            return None
        local_date, excel_date_serial = source_date
        return OrdinaryRow(
            local_date=local_date,
            excel_date_serial=excel_date_serial,
            account=account,
            amount=amount,
            currency=currency,
            operation_amount=operation_amount,
            operation_currency=operation_currency,
            category=category,
            tags=tags,
            comment=comment,
        )

    def transfer(self, source_date: tuple[date, Decimal] | None) -> TransferRow | None:
        outgoing = self.text(1)
        incoming = self.text(2)
        outgoing_amount = self.amount(3)
        outgoing_currency = self.currency(4)
        incoming_amount = self.amount(5)
        incoming_currency = self.currency(6)
        comment = self.comment(7)
        if (
            self.issues
            or source_date is None
            or outgoing is None
            or outgoing_amount is None
            or outgoing_currency is None
            or incoming is None
            or incoming_amount is None
            or incoming_currency is None
        ):
            return None
        if outgoing_amount != incoming_amount:
            self.issue(5, IssueCode.UNEQUAL_TRANSFER)
        local_date, excel_date_serial = source_date
        return TransferRow(
            local_date=local_date,
            excel_date_serial=excel_date_serial,
            outgoing_account=outgoing,
            outgoing_amount=outgoing_amount,
            outgoing_currency=outgoing_currency,
            incoming_account=incoming,
            incoming_amount=incoming_amount,
            incoming_currency=incoming_currency,
            comment=comment,
        )

    def parse(self, *, today: date, epoch_1904: bool) -> WorkbookRow:
        extra_columns = [column for column in self.cells if column >= len(self.headers)]
        if extra_columns:
            self.issue(extra_columns[0], IssueCode.EXTRA_COLUMN)
        source_date = self.source_date(today=today, epoch_1904=epoch_1904)
        data = (
            self.transfer(source_date)
            if self.sheet == "Переводы"
            else self.ordinary(source_date)
        )
        return WorkbookRow(
            sheet=self.sheet,
            number=self.number,
            raw_fields={
                self.headers[column]: cell.value
                for column, cell in self.cells.items()
                if column < len(self.headers) and cell.value is not None
            },
            data=data,
            issues=tuple(self.issues),
        )


def _sheet_rows(
    package: XlsxPackage,
    sheet: SheetName,
    part: str,
    strings: list[_Cell | None],
    *,
    today: date,
    epoch_1904: bool,
) -> Iterator[WorkbookRow]:
    headers = _HEADERS[sheet]
    number = 0
    found_headers = False
    for node in package.xml(
        part,
        _MAIN + "worksheet",
        (_MAIN + "sheetData", _MAIN + "row"),
        unique_children=(_MAIN + "sheetData",),
    ):
        ref = node.attrib.get("r", str(number + 1))
        if _ROW_NUMBER.fullmatch(ref) is None or not number < int(ref) <= _EXCEL_ROWS:
            reject(IssueCode.COORDINATE)
        number = int(ref)
        if number == 1:
            continue
        cells = _row_cells(node, number, strings)
        if number == 2:
            if cells == {
                column: _Cell("text", header) for column, header in enumerate(headers)
            }:
                found_headers = True
                continue
        if not found_headers:
            raise InvalidWorkbook(ParserIssue(code=IssueCode.HEADERS, sheet=sheet))
        if cells:
            yield _RowValidation(sheet, number, cells).parse(
                today=today, epoch_1904=epoch_1904
            )
    if not found_headers:
        raise InvalidWorkbook(ParserIssue(code=IssueCode.HEADERS, sheet=sheet))


def _workbook_sheets(
    package: XlsxPackage, workbook: str
) -> tuple[dict[str, str], bool]:
    sheets: dict[str, str] = {}
    epoch_1904 = False
    for node in package.xml(
        workbook,
        _MAIN + "workbook",
        (_MAIN + "workbookPr",),
        (_MAIN + "sheets", _MAIN + "sheet"),
        unique_children=(_MAIN + "workbookPr", _MAIN + "sheets"),
    ):
        if node.tag == _MAIN + "workbookPr":
            date_system = node.attrib.get("date1904", "0")
            if date_system not in ("0", "1", "false", "true"):
                reject()
            epoch_1904 = date_system in ("1", "true")
        else:
            name, rel = node.attrib.get("name", ""), node.attrib.get(_REL_ID, "")
            if not name or not rel or name in sheets or rel in sheets.values():
                reject(IssueCode.SHEETS)
            sheets[name] = rel
    if sheets.keys() != _HEADERS.keys():
        reject(IssueCode.SHEETS)
    return sheets, epoch_1904


def _parse(package: XlsxPackage, today: date) -> Iterator[WorkbookEvent]:
    workbooks = [
        target
        for kind, target in package.relationships("").values()
        if kind == OFFICE_RELS + "/officeDocument"
    ]
    if len(workbooks) != 1 or package.content_type(workbooks[0]) != WORKBOOK_XML_TYPE:
        reject()
    workbook = workbooks[0]
    sheets, epoch_1904 = _workbook_sheets(package, workbook)
    yield WorkbookMetadata(date_system="1904" if epoch_1904 else "1900")
    relationships = package.relationships(workbook)
    string_parts = [
        target
        for kind, target in relationships.values()
        if kind == OFFICE_RELS + "/sharedStrings"
    ]
    if len(string_parts) > 1:
        reject()
    strings = []
    if string_parts:
        if package.content_type(string_parts[0]) != _FORMAT + "sharedstrings+xml":
            reject()
        strings = [
            _string(node)
            for node in package.xml(string_parts[0], _MAIN + "sst", (_MAIN + "si",))
        ]
    count = movements = 0
    blocked = False
    parts: set[str] = set()
    for sheet in _HEADERS:
        kind, part = relationships.get(sheets[sheet], ("", ""))
        if (
            kind != OFFICE_RELS + "/worksheet"
            or part in parts
            or package.content_type(part) != _FORMAT + "worksheet+xml"
        ):
            reject(IssueCode.SHEETS)
        parts.add(part)
        for row in _sheet_rows(
            package, sheet, part, strings, today=today, epoch_1904=epoch_1904
        ):
            count += 1
            if count > WORKBOOK_MAX_SOURCE_ROWS:
                reject(IssueCode.SOURCE_ROWS)
            if row.data is None:
                blocked = True
            else:
                movements += 2 if isinstance(row.data, TransferRow) else 1
            yield row
    package.finish()
    yield WorkbookSummary(
        source_rows=count,
        movements=movements,
        blocked=blocked or not count,
        issue=None if count else ParserIssue(code=IssueCode.EMPTY),
    )


def parse_workbook(path: Path, *, today: date) -> Iterator[WorkbookEvent]:
    """Only a terminal summary represents a fully checked source workbook."""
    try:
        with path.open("rb") as handle:
            check_input(handle)
            with ZipFile(handle) as archive:
                yield from _parse(XlsxPackage(handle, archive), today)
    except InvalidWorkbook as error:
        yield error.issue
    except ExpatError as error:
        if error.code == errors.codes[errors.XML_ERROR_NO_MEMORY]:
            raise MemoryError from None
        yield ParserIssue(code=IssueCode.FILE)
    except BadZipFile, OSError, UnicodeError, zlib.error:
        yield ParserIssue(code=IssueCode.FILE)
