import json
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import pytest

from tests.support.money_manager_xlsx import CASES, build_workbook

EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "docs/examples/money_manager/money_manager_xlsx_v1"
)
NS = {
    "x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "p": "http://schemas.openxmlformats.org/package/2006/relationships",
    "ct": "http://schemas.openxmlformats.org/package/2006/content-types",
}
EXPENSES = "Расходы"
INCOME = "Доходы"
TRANSFERS = "Переводы"
ORDINARY_HEADERS = (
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
TRANSFER_HEADERS = (
    "Дата и время",
    "Исходящий счет",
    "Входящий счет",
    "Сумма в исходящей валюте счета",
    "Валюта исходящего счета",
    "Сумма во входящей валюте счета",
    "Валюта входящего счета",
    "Комментарий",
)


def required(element: ET.Element, path: str) -> ET.Element:
    node = element.find(path, NS)
    assert node is not None, path
    return node


@dataclass(frozen=True)
class WorkbookView:
    workbook: ET.Element
    sheets: dict[str, ET.Element]
    strings: list[str]

    @classmethod
    def read(cls, data: bytes) -> WorkbookView:
        with ZipFile(BytesIO(data)) as archive:
            assert archive.testzip() is None
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            worksheet_parts = {
                link.attrib["Id"]: link.attrib["Target"]
                for link in relationships.findall("p:Relationship", NS)
                if link.attrib["Type"].endswith("/worksheet")
            }
            content_types = ET.fromstring(archive.read("[Content_Types].xml"))
            worksheet_overrides = {
                part.attrib["PartName"]
                for part in content_types.findall("ct:Override", NS)
                if part.attrib["ContentType"].endswith(".worksheet+xml")
            }
            assert worksheet_overrides == set(worksheet_parts.values())
            sheets = {
                sheet.attrib["name"]: ET.fromstring(
                    archive.read(worksheet_parts[sheet.attrib[f"{{{NS['r']}}}id"]][1:])
                )
                for sheet in workbook.findall("x:sheets/x:sheet", NS)
            }
            assert len(sheets) == len(worksheet_parts)
            strings = [
                "".join(text.text or "" for text in item.findall(".//x:t", NS))
                for item in ET.fromstring(archive.read("xl/sharedStrings.xml")).findall(
                    "x:si", NS
                )
            ]
        return cls(workbook, sheets, strings)

    def rows(self, sheet: str) -> list[ET.Element]:
        return self.sheets[sheet].findall("x:sheetData/x:row", NS)

    def cell(self, sheet: str, ref: str) -> ET.Element:
        return required(self.sheets[sheet], f"x:sheetData/x:row/x:c[@r='{ref}']")

    def value(self, cell: ET.Element) -> str | None:
        value = cell.findtext("x:v", namespaces=NS)
        match cell.get("t"):
            case "s":
                assert value is not None
                return self.strings[int(value)]
            case "inlineStr":
                return "".join(
                    node.text or "" for node in cell.findall("x:is//x:t", NS)
                )
            case _:
                return value


def test_approved_example_matches_source_coordinates_dates_and_amounts() -> None:
    workbook = WorkbookView.read(EXAMPLE.with_suffix(".xlsx").read_bytes())
    expected = json.loads(EXAMPLE.with_suffix(".expected.json").read_text("utf-8"))

    assert tuple(workbook.sheets) == (EXPENSES, INCOME, TRANSFERS)
    for sheet in workbook.sheets:
        headers = tuple(workbook.value(cell) for cell in workbook.rows(sheet)[1])
        assert headers == (TRANSFER_HEADERS if sheet == TRANSFERS else ORDINARY_HEADERS)

    records = {
        (sheet, int(row.attrib["r"]))
        for sheet in workbook.sheets
        for row in workbook.rows(sheet)[2:]
    }
    assert records == {
        (item["source"]["sheet"], item["source"]["row"])
        for item in expected["movements"]
    }
    assert len(records) == expected["source_record_count"] == 6
    assert (
        len(expected["movements"])
        == expected["movement_count_after_explicit_decisions"]
        == 7
    )

    for item in expected["movements"]:
        source = item["source"]
        sheet, row = source["sheet"], source["row"]
        date_cell = workbook.cell(sheet, f"A{row}")
        assert date_cell.get("t") == "n"
        serial = Decimal(required(date_cell, "x:v").text or "")
        day = date(1899, 12, 30) + timedelta(days=int(serial))
        assert day.isoformat() == item["occurred_on"]
        if source.get("side") == "incoming":
            account_column, amount_column = "C", "F"
        else:
            account_column = "B" if sheet == TRANSFERS else "C"
            amount_column = "D"
        account = workbook.value(workbook.cell(sheet, f"{account_column}{row}"))
        assert expected["account_mapping"][account] == item["account"]
        cell = workbook.cell(sheet, f"{amount_column}{row}")
        assert cell.get("t") == "n"
        magnitude = Decimal(required(cell, "x:v").text or "")
        sign = -1 if sheet == EXPENSES or source.get("side") == "outgoing" else 1
        assert sign * magnitude == Decimal(item["amount"])


def test_approved_case_returns_exact_approved_bytes() -> None:
    assert build_workbook("approved") == EXAMPLE.with_suffix(".xlsx").read_bytes()


@pytest.mark.parametrize("case_id", ["truncated_zip", "csv_disguised_as_xlsx"])
def test_invalid_container_is_unreadable(case_id: str) -> None:
    data = build_workbook(case_id)
    if case_id == "truncated_zip":
        assert data.startswith(b"PK\x03\x04")
    else:
        assert data.decode("utf-8").splitlines() == ["Date,Amount", "2026-10-01,10.00"]
    with pytest.raises(BadZipFile), ZipFile(BytesIO(data)):
        pytest.fail("Expected an unreadable XLSX container")


@pytest.mark.parametrize(
    ("case_id", "names"),
    [
        ("reordered_sheets", (TRANSFERS, INCOME, EXPENSES)),
        ("missing_sheet", (EXPENSES, INCOME)),
        ("extra_sheet", (EXPENSES, INCOME, TRANSFERS, "Архив")),
    ],
)
def test_sheet_order_and_membership(case_id: str, names: tuple[str, ...]) -> None:
    workbook = WorkbookView.read(build_workbook(case_id))
    assert tuple(workbook.sheets) == names
    for sheet in names:
        assert workbook.rows(sheet)[1].attrib["r"] == "2"


@pytest.mark.parametrize(
    ("case_id", "counts"),
    [("empty_sheet", (3, 2, 0)), ("empty_workbook", (0, 0, 0))],
)
def test_empty_sheets_keep_their_headers(case_id: str, counts: tuple[int, ...]) -> None:
    workbook = WorkbookView.read(build_workbook(case_id))
    assert tuple(len(workbook.rows(sheet)) - 2 for sheet in workbook.sheets) == counts
    for sheet in workbook.sheets:
        assert tuple(workbook.value(cell) for cell in workbook.rows(sheet)[1]) == (
            TRANSFER_HEADERS if sheet == TRANSFERS else ORDINARY_HEADERS
        )


def test_hidden_records_and_blank_physical_row() -> None:
    hidden = WorkbookView.read(build_workbook("hidden_sheet"))
    assert (
        required(hidden.workbook, f"x:sheets/x:sheet[@name='{INCOME}']").get("state")
        == "hidden"
    )
    assert len(hidden.rows(INCOME)[2:]) == 2
    partial = WorkbookView.read(build_workbook("partial_hidden_row"))
    assert (
        required(partial.workbook, f"x:sheets/x:sheet[@name='{INCOME}']").get("state")
        == "hidden"
    )
    assert partial.sheets[INCOME].find(".//x:c[@r='C4']", NS) is None
    assert partial.value(partial.cell(INCOME, "D4")) == "300"

    with_blank_row = WorkbookView.read(build_workbook("blank_row"))
    assert [row.attrib["r"] for row in with_blank_row.rows(EXPENSES)] == [
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
    ]
    assert list(with_blank_row.rows(EXPENSES)[3]) == []
    assert with_blank_row.value(with_blank_row.cell(EXPENSES, "D5")) == "200.25"


@pytest.mark.parametrize(
    ("case_id", "sheet", "ref", "cell_type", "value"),
    [
        ("wrong_header_order", EXPENSES, "D2", "inlineStr", "Валюта счета"),
        ("extra_column", EXPENSES, "J3", "inlineStr", "Неожиданное значение"),
        ("styled_empty_cell", EXPENSES, "J3", None, None),
        ("formula_cached_value", EXPENSES, "D3", "n", "1000"),
        ("excel_error", EXPENSES, "D3", "e", "#VALUE!"),
        ("literal_equals_text", EXPENSES, "I3", "inlineStr", "=1+1"),
        ("trailing_money_zero", EXPENSES, "D3", "n", "1.230"),
        ("fractional_kopeck", EXPENSES, "D3", "n", "1.231"),
        ("zero_money", EXPENSES, "D3", "n", "-0.00"),
        ("negative_money", EXPENSES, "D3", "n", "-1.23"),
        ("text_money", EXPENSES, "D3", "inlineStr", "1,23"),
        ("nonfinite_money", EXPENSES, "D3", "n", "NaN"),
        ("maximum_money", EXPENSES, "D3", "n", "9999999999999999.99"),
        ("money_overflow", EXPENSES, "D3", "n", "10000000000000000.00"),
        ("non_rub", EXPENSES, "E3", "inlineStr", "USD"),
        ("partial_currency_pair", EXPENSES, "F3", "n", "1000"),
        ("different_operation_amount", EXPENSES, "F3", "n", "1000.01"),
        ("text_date", EXPENSES, "A4", "inlineStr", "03.10.2026 23:45"),
        ("fake_leap_day", EXPENSES, "A4", "n", "60"),
        ("future_date", EXPENSES, "A4", "n", "46301"),
        ("invalid_transfer_side", TRANSFERS, "G3", "inlineStr", "USD"),
        ("unequal_transfer", TRANSFERS, "F3", "n", "999.99"),
    ],
)
def test_cell_cases_have_the_intended_excel_types_and_values(
    case_id: str,
    sheet: str,
    ref: str,
    cell_type: str | None,
    value: str | None,
) -> None:
    workbook = WorkbookView.read(build_workbook(case_id))
    cell = workbook.cell(sheet, ref)
    assert cell.get("t") == cell_type
    assert workbook.value(cell) == value
    assert cell.findtext("x:f", namespaces=NS) == (
        "500+500" if case_id == "formula_cached_value" else None
    )
    if case_id == "wrong_header_order":
        assert workbook.value(workbook.cell(EXPENSES, "E2")) == "Сумма в валюте счета"
    if case_id == "styled_empty_cell":
        assert cell.get("s") is not None
    if case_id == "different_operation_amount":
        assert workbook.value(workbook.cell(EXPENSES, "G3")) == "RUB"
    if case_id == "partial_currency_pair":
        assert workbook.value(workbook.cell(EXPENSES, "G3")) is None
    if case_id in {"invalid_transfer_side", "unequal_transfer"}:
        assert workbook.value(workbook.cell(TRANSFERS, "D3")) == "1000"


def test_1900_and_1904_keep_the_same_local_dates() -> None:
    original = WorkbookView.read(build_workbook("approved"))
    alternate = WorkbookView.read(build_workbook("date_system_1904"))
    assert original.workbook.find("x:workbookPr", NS) is None
    assert required(alternate.workbook, "x:workbookPr").get("date1904") == "1"
    for sheet in original.sheets:
        for row in original.rows(sheet)[2:]:
            ref = f"A{row.attrib['r']}"
            old = Decimal(required(original.cell(sheet, ref), "x:v").text or "")
            new = Decimal(required(alternate.cell(sheet, ref), "x:v").text or "")
            assert old - new == 1462
    serial = Decimal(required(alternate.cell(EXPENSES, "A4"), "x:v").text or "")
    assert date(1904, 1, 1) + timedelta(days=int(serial)) == date(2026, 10, 3)
    assert round((serial % 1) * 1440) == 23 * 60 + 45


@pytest.mark.parametrize(
    ("case_id", "size"),
    [("upload_size_limit", 10_485_760), ("upload_size_exceeded", 10_485_761)],
)
def test_upload_byte_boundary_is_a_readable_xlsx(case_id: str, size: int) -> None:
    data = build_workbook(case_id)
    assert len(data) == size
    workbook = WorkbookView.read(data)
    assert tuple(len(workbook.rows(sheet)) - 2 for sheet in workbook.sheets) == (
        3,
        2,
        1,
    )
    with ZipFile(BytesIO(data)) as archive:
        ET.fromstring(archive.read("xl/styles.xml"))
        assert sum(part.file_size for part in archive.infolist()) < 50 * 1024**2


@pytest.mark.parametrize(
    ("case_id", "counts", "movement_count"),
    [
        ("source_rows_limit", (5000, 5000, 0), 10_000),
        ("source_rows_exceeded", (5000, 5001, 0), 10_001),
        ("movement_count_limit", (0, 0, 10_000), 20_000),
        ("sparse_row", (0, 0, 1), 2),
    ],
)
def test_row_limits_count_source_records_across_sheets(
    case_id: str,
    counts: tuple[int, int, int],
    movement_count: int,
) -> None:
    workbook = WorkbookView.read(build_workbook(case_id))
    assert tuple(len(workbook.rows(sheet)) - 2 for sheet in workbook.sheets) == counts
    actual_movements = 0
    for sheet in workbook.sheets:
        for row in workbook.rows(sheet)[2:]:
            number = row.attrib["r"]
            actual_movements += int(
                required(row, f"x:c[@r='D{number}']").get("t") == "n"
            )
            if sheet == TRANSFERS:
                actual_movements += int(
                    required(row, f"x:c[@r='F{number}']").get("t") == "n"
                )
    assert actual_movements == movement_count
    if case_id == "sparse_row":
        assert workbook.rows(TRANSFERS)[2].get("r") == "10005"
    if case_id.startswith("source_rows"):
        assert (
            required(workbook.workbook, f"x:sheets/x:sheet[@name='{INCOME}']").get(
                "state"
            )
            == "hidden"
        )


@pytest.mark.parametrize(
    ("case_id", "ref", "kind", "length"),
    [
        ("field_length_limit", "H3", "s", 8192),
        ("field_length_exceeded", "H3", "s", 8193),
        ("comment_length_limit", "I3", "inlineStr", 2000),
        ("comment_length_exceeded", "I3", "inlineStr", 2001),
    ],
)
def test_text_limits_count_unicode_code_points(
    case_id: str, ref: str, kind: str, length: int
) -> None:
    workbook = WorkbookView.read(build_workbook(case_id))
    cell = workbook.cell(EXPENSES, ref)
    assert cell.get("t") == kind
    value = workbook.value(cell)
    assert value is not None
    assert len(value) == length < len(value.encode("utf-8"))
    assert len(value.encode("utf-16-le")) // 2 == length + 1
    assert value.startswith(" \n") and value.endswith(" ")
    if kind == "s":
        assert len(workbook.strings) == 1


def test_fixture_generation_is_reproducible_and_independent() -> None:
    original = build_workbook("approved")
    variant = build_workbook("fractional_kopeck")
    assert variant != original
    assert build_workbook("extra_sheet") != variant
    assert build_workbook("fractional_kopeck") == variant
    assert build_workbook("approved") == original


def test_catalogue_records_user_facing_diagnostics_and_clock() -> None:
    for case in CASES.values():
        if case.outcome == "valid":
            assert case.diagnostic is None
            continue
        diagnostic = case.diagnostic
        assert diagnostic is not None
        assert diagnostic.reason and diagnostic.action
        if diagnostic.row is not None:
            assert diagnostic.sheet in (EXPENSES, INCOME, TRANSFERS)
            assert diagnostic.field
        if diagnostic.side is not None:
            assert diagnostic.sheet == TRANSFERS
            assert diagnostic.side in ("outgoing", "incoming")

    assert CASES["empty_workbook"].outcome == "empty"
    assert CASES["unequal_transfer"].outcome == "warning"
    today = CASES["future_date"].today
    assert today is not None and today == date(2026, 10, 5)
    future_workbook = WorkbookView.read(build_workbook("future_date"))
    serial = int(required(future_workbook.cell(EXPENSES, "A4"), "x:v").text or "")
    assert date(1899, 12, 30) + timedelta(days=serial) == today + timedelta(days=1)
    incoming = CASES["invalid_transfer_side"].diagnostic
    assert incoming is not None
    assert (incoming.sheet, incoming.row, incoming.field, incoming.side) == (
        TRANSFERS,
        3,
        "Валюта входящего счета",
        "incoming",
    )
    broken = CASES["truncated_zip"].diagnostic
    assert broken is not None
    assert (broken.sheet, broken.row, broken.field, broken.side) == (None,) * 4
