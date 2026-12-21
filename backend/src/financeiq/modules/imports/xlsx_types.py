"""Internal records exchanged by the Money Manager parser and its consumer."""

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from financeiq.modules.imports.limits import (
    WORKBOOK_MAX_MOVEMENTS,
    WORKBOOK_MAX_SOURCE_ROWS,
)

type SheetName = Literal["Расходы", "Доходы", "Переводы"]
type Side = Literal["outgoing", "incoming"]
type ExcelDateSystem = Literal["1900", "1904"]


class IssueCode(StrEnum):
    FILE = "invalid_workbook"
    FORMAT = "unsupported_workbook_format"
    FILE_SIZE = "workbook_size_limit"
    ZIP_ENTRIES = "zip_entry_limit"
    ZIP_PART = "zip_part_size_limit"
    ZIP_TOTAL = "zip_total_size_limit"
    XML_DEPTH = "xml_depth_limit"
    UNSAFE_CONTENT = "unsafe_workbook_content"
    SHEETS = "invalid_sheets"
    HEADERS = "invalid_headers"
    COORDINATE = "invalid_coordinate"
    EXTRA_COLUMN = "extra_column"
    SOURCE_ROWS = "source_row_limit"
    FIELD_LENGTH = "field_length_limit"
    COMMENT_LENGTH = "comment_length_limit"
    REQUIRED = "required_field"
    TEXT = "expected_text"
    FORMULA = "formula"
    EXCEL_ERROR = "excel_error"
    DATE = "invalid_date"
    LEAP_DAY = "invalid_excel_leap_day"
    FUTURE_DATE = "future_date"
    MONEY = "invalid_money"
    MONEY_RANGE = "money_range"
    MONEY_PRECISION = "money_precision"
    POSITIVE = "expected_positive_amount"
    CURRENCY = "unsupported_currency"
    OPERATION_PAIR = "incomplete_operation_currency_pair"
    OPERATION_AMOUNT = "different_operation_amount"
    UNEQUAL_TRANSFER = "unequal_transfer"
    EMPTY = "empty_workbook"


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ParserIssue(_Record):
    event: Literal["rejected"] = "rejected"
    code: IssueCode
    sheet: SheetName | None = None
    row: int | None = None
    field: str | None = None
    side: Side | None = None

    @property
    def reason(self) -> str:
        return _REASONS[self.code]

    @property
    def action(self) -> str:
        return _ACTIONS.get(
            self.code, "Исправьте запись в источнике и загрузите новую книгу."
        )


class OrdinaryRow(_Record):
    layout: Literal["ordinary"] = "ordinary"
    local_date: date
    excel_date_serial: Decimal
    account: str
    amount: Decimal
    currency: Literal["RUB"] = "RUB"
    operation_amount: Decimal | None
    operation_currency: Literal["RUB"] | None
    category: str | None
    tags: str | None
    comment: str | None


class TransferRow(_Record):
    layout: Literal["transfer"] = "transfer"
    local_date: date
    excel_date_serial: Decimal
    outgoing_account: str
    outgoing_amount: Decimal
    incoming_account: str
    incoming_amount: Decimal
    outgoing_currency: Literal["RUB"] = "RUB"
    incoming_currency: Literal["RUB"] = "RUB"
    comment: str | None


class WorkbookMetadata(_Record):
    event: Literal["metadata"] = "metadata"
    date_system: ExcelDateSystem


class WorkbookRow(_Record):
    event: Literal["row"] = "row"
    sheet: SheetName
    number: int = Field(ge=3, le=1_048_576)
    raw_fields: dict[str, str]
    data: Annotated[OrdinaryRow | TransferRow, Field(discriminator="layout")] | None
    issues: tuple[ParserIssue, ...] = ()


class WorkbookSummary(_Record):
    event: Literal["complete"] = "complete"
    source_rows: int = Field(ge=0, le=WORKBOOK_MAX_SOURCE_ROWS)
    movements: int = Field(ge=0, le=WORKBOOK_MAX_MOVEMENTS)
    blocked: bool
    issue: ParserIssue | None = None


type WorkbookEvent = Annotated[
    WorkbookMetadata | WorkbookRow | WorkbookSummary | ParserIssue,
    Field(discriminator="event"),
]

_REASONS = {
    IssueCode.FILE: "Книга XLSX повреждена или имеет некорректную структуру контейнера.",
    IssueCode.FORMAT: "Нужна читаемая книга XLSX профиля Money Manager.",
    IssueCode.FILE_SIZE: "Размер книги превышает 10 MiB.",
    IssueCode.ZIP_ENTRIES: "В контейнере больше 1 000 записей ZIP.",
    IssueCode.ZIP_PART: "Распакованная часть ZIP превышает 50 MiB.",
    IssueCode.ZIP_TOTAL: "Распакованное содержимое ZIP превышает 100 MiB.",
    IssueCode.XML_DEPTH: "Глубина вложенности XML превышает 64.",
    IssueCode.UNSAFE_CONTENT: "Книга содержит запрещённое содержимое или внешнюю связь.",
    IssueCode.SHEETS: "Состав листов не соответствует профилю Money Manager.",
    IssueCode.HEADERS: "Заголовки или их порядок не соответствуют профилю.",
    IssueCode.COORDINATE: "В книге противоречивые координаты строк или ячеек.",
    IssueCode.EXTRA_COLUMN: "За пределами таблицы есть значение.",
    IssueCode.SOURCE_ROWS: "В книге больше 10 000 исходных записей.",
    IssueCode.FIELD_LENGTH: "Значение поля длиннее 8 192 символов.",
    IssueCode.COMMENT_LENGTH: "Комментарий длиннее 2 000 символов.",
    IssueCode.REQUIRED: "Заполните обязательное поле.",
    IssueCode.TEXT: "В ячейке ожидается текст.",
    IssueCode.FORMULA: "В ячейке находится формула. Укажите обычное значение.",
    IssueCode.EXCEL_ERROR: "В ячейке указана ошибка Excel.",
    IssueCode.DATE: "Укажите корректную числовую дату Excel.",
    IssueCode.LEAP_DAY: "29.02.1900 не является календарной датой.",
    IssueCode.FUTURE_DATE: "Дата операции позже сегодняшнего дня в Europe/Saratov.",
    IssueCode.MONEY: "Сумма должна быть конечным числом в ячейке Excel.",
    IssueCode.MONEY_RANGE: "Сумма превышает допустимый диапазон.",
    IssueCode.MONEY_PRECISION: "Сумма содержит доли копейки.",
    IssueCode.POSITIVE: "Исходная сумма должна быть больше нуля.",
    IssueCode.CURRENCY: "Валюта должна быть RUB.",
    IssueCode.OPERATION_PAIR: "Дополнительная сумма и валюта заполняются вместе.",
    IssueCode.OPERATION_AMOUNT: "Сумма операции отличается от суммы в валюте счета.",
    IssueCode.UNEQUAL_TRANSFER: "Неравные суммы сторон нельзя связать как собственный перевод.",
    IssueCode.EMPTY: "Нет операций для импорта.",
}
_REEXPORT = "Получите читаемую выгрузку Money Manager и загрузите её заново."
_STRUCTURE = "Исправьте структуру выгрузки и загрузите новую книгу."
_ACTIONS = {
    IssueCode.FILE: _REEXPORT,
    IssueCode.FORMAT: _REEXPORT,
    IssueCode.FILE_SIZE: "Подготовьте XLSX размером до 10 MiB включительно.",
    IssueCode.ZIP_ENTRIES: _REEXPORT,
    IssueCode.ZIP_PART: _REEXPORT,
    IssueCode.ZIP_TOTAL: _REEXPORT,
    IssueCode.XML_DEPTH: _REEXPORT,
    IssueCode.UNSAFE_CONTENT: _REEXPORT,
    IssueCode.SHEETS: _STRUCTURE,
    IssueCode.HEADERS: _STRUCTURE,
    IssueCode.COORDINATE: _STRUCTURE,
    IssueCode.EXTRA_COLUMN: _STRUCTURE,
    IssueCode.SOURCE_ROWS: "Подготовьте выгрузку с периодом до 10 000 записей.",
    IssueCode.UNEQUAL_TRANSFER: "Проверьте назначение обоих движений.",
    IssueCode.EMPTY: "Загрузите книгу с операциями.",
}
