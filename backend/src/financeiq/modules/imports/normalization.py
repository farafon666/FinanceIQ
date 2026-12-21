"""Convert validated source records into provisional rows and movements."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from financeiq.modules.imports.xlsx_types import (
    ParserIssue,
    SheetName,
    TransferRow,
    WorkbookRow,
)

FORMAT_CODE = "money_manager_xlsx_v1"


@dataclass(frozen=True, slots=True)
class StagedMovement:
    source_account_name: str
    side: Literal["single", "outgoing", "incoming"]
    occurred_on: date
    amount: Decimal
    source_comment: str


@dataclass(frozen=True, slots=True)
class StagedRow:
    sheet_name: SheetName
    row_number: int
    source_values: dict[str, object] | None
    raw_payload: dict[str, object] | None
    validation_errors: list[dict[str, object]]
    movements: tuple[StagedMovement, ...]


def _diagnostic(issue: ParserIssue) -> dict[str, object]:
    return {
        **issue.model_dump(mode="json", exclude={"event"}),
        "reason": issue.reason,
        "action": issue.action,
    }


def normalize_workbook_row(row: WorkbookRow) -> StagedRow:
    issues = [_diagnostic(issue) for issue in row.issues]
    data = row.data
    if data is None:
        return StagedRow(
            row.sheet, row.number, None, {"fields": row.raw_fields}, issues, ()
        )

    source_values = {
        "format_code": FORMAT_CODE,
        **data.model_dump(mode="json", exclude={"local_date"}),
    }
    description = data.comment or ""
    movements: tuple[StagedMovement, ...]
    if isinstance(data, TransferRow):
        movements = (
            StagedMovement(
                data.outgoing_account,
                "outgoing",
                data.local_date,
                data.outgoing_amount.copy_negate(),
                description,
            ),
            StagedMovement(
                data.incoming_account,
                "incoming",
                data.local_date,
                data.incoming_amount,
                description,
            ),
        )
    else:
        amount = data.amount.copy_negate() if row.sheet == "Расходы" else data.amount
        movements = (
            StagedMovement(
                data.account, "single", data.local_date, amount, description
            ),
        )
    return StagedRow(
        row.sheet,
        row.number,
        source_values,
        {"warnings": issues} if issues else None,
        [],
        movements,
    )
