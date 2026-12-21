from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from financeiq.modules.imports.xlsx_parser import parse_workbook
from financeiq.modules.imports.xlsx_types import (
    OrdinaryRow,
    ParserIssue,
    WorkbookMetadata,
    WorkbookRow,
    WorkbookSummary,
)
from tests.support.money_manager_xlsx import CASES, build_workbook


@pytest.mark.parametrize(
    ("case_id", "date_system"), [("approved", "1900"), ("date_system_1904", "1904")]
)
def test_approved_workbook_preserves_source_records(
    tmp_path: Path, case_id: str, date_system: str
) -> None:
    workbook = tmp_path / "workbook.xlsx"
    workbook.write_bytes(build_workbook(case_id))

    metadata, *rows, summary = parse_workbook(workbook, today=date(2026, 10, 5))

    assert isinstance(metadata, WorkbookMetadata)
    assert metadata.date_system == date_system
    assert summary == WorkbookSummary(source_rows=6, movements=7, blocked=False)
    assert all(isinstance(row, WorkbookRow) for row in rows)
    expenses = [
        row for row in rows if isinstance(row, WorkbookRow) and row.sheet == "Расходы"
    ]
    assert [row.number for row in expenses] == [3, 4, 5]
    data = expenses[1].data
    assert isinstance(data, OrdinaryRow)
    assert data.local_date == date(2026, 10, 3)
    assert data.excel_date_serial == Decimal(expenses[1].raw_fields["Дата и время"])
    assert expenses[1].raw_fields["Сумма в валюте счета"] == "200.25"
    assert data.amount == Decimal("200.25")


@pytest.mark.parametrize("case_id", CASES)
def test_parser_matches_approved_fixture_outcomes(case_id: str, tmp_path: Path) -> None:
    case = CASES[case_id]
    workbook = tmp_path / "workbook.xlsx"
    workbook.write_bytes(build_workbook(case_id))

    *events, final = parse_workbook(workbook, today=case.today or date(2026, 10, 5))

    if case.outcome == "invalid":
        assert isinstance(final, ParserIssue) or (
            isinstance(final, WorkbookSummary) and final.blocked
        )
    else:
        assert isinstance(final, WorkbookSummary)
        assert final.blocked == (case.outcome == "empty")
    if case.diagnostic and case.diagnostic.row:
        assert any(
            issue.field == case.diagnostic.field and issue.side == case.diagnostic.side
            for event in events
            if isinstance(event, WorkbookRow)
            and event.sheet == case.diagnostic.sheet
            and event.number == case.diagnostic.row
            for issue in event.issues
        )
