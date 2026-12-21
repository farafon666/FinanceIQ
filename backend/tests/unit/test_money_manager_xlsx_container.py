import struct
from datetime import date
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from financeiq.modules.imports.xlsx_parser import parse_workbook
from financeiq.modules.imports.xlsx_types import (
    IssueCode,
    ParserIssue,
    WorkbookEvent,
    WorkbookSummary,
)
from tests.support.money_manager_xlsx import build_workbook

_MIB = 1024**2
_BLOCK = bytes(_MIB)


def _parts() -> dict[str, bytes]:
    with ZipFile(BytesIO(build_workbook("approved"))) as workbook:
        return {name: workbook.read(name) for name in workbook.namelist()}


def _add_parts(archive: ZipFile, parts: dict[str, bytes]) -> None:
    for name, value in parts.items():
        archive.writestr(name, value)


def _add_bytes(archive: ZipFile, name: str, length: int) -> None:
    blocks, remainder = divmod(length, len(_BLOCK))
    with archive.open(name, "w") as member:
        for _ in range(blocks):
            member.write(_BLOCK)
        member.write(_BLOCK[:remainder])


def _last(path: Path) -> WorkbookEvent:
    for event in parse_workbook(path, today=date(2026, 10, 5)):
        if isinstance(event, WorkbookSummary | ParserIssue):
            return event
    pytest.fail("No terminal parser event")


@pytest.mark.parametrize("extra", [0, 1])
def test_entry_limit_includes_directories(tmp_path: Path, extra: int) -> None:
    path = tmp_path / "workbook.xlsx"
    parts = _parts()
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        _add_parts(archive, parts)
        for index in range(1_000 + extra - len(parts)):
            archive.mkdir(f"directory{index}/")
    result = _last(path)
    if extra:
        assert isinstance(result, ParserIssue) and result.code is IssueCode.ZIP_ENTRIES
    else:
        assert isinstance(result, WorkbookSummary) and not result.blocked


@pytest.mark.parametrize(
    ("sizes", "code"),
    [
        ((50 * _MIB,), None),
        ((50 * _MIB + 1,), IssueCode.ZIP_PART),
        ((50 * _MIB, 50 * _MIB), None),
        ((50 * _MIB, 50 * _MIB + 1), IssueCode.ZIP_TOTAL),
    ],
)
def test_uncompressed_byte_boundaries(
    tmp_path: Path, sizes: tuple[int, ...], code: IssueCode | None
) -> None:
    path = tmp_path / "workbook.xlsx"
    parts = _parts()
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        _add_parts(archive, parts)
        for index, size in enumerate(sizes):
            if index:
                size -= sum(map(len, parts.values()))
            _add_bytes(archive, f"padding{index}.bin", size)
    result = _last(path)
    if code is None:
        assert isinstance(result, WorkbookSummary) and not result.blocked
    else:
        assert isinstance(result, ParserIssue) and result.code is code


@pytest.mark.parametrize("total", [False, True])
def test_limits_count_inflated_bytes_when_size_fields_disagree(
    tmp_path: Path, total: bool
) -> None:
    path = tmp_path / "workbook.xlsx"
    parts = _parts()
    name = "padding.bin"
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        _add_parts(archive, parts)
        if total:
            _add_bytes(archive, "first.bin", 50 * _MIB)
        excess_size = 50 * _MIB + 1
        if total:
            excess_size -= sum(map(len, parts.values()))
        _add_bytes(archive, name, excess_size)
        local_offset = archive.getinfo(name).header_offset
    raw = bytearray(path.read_bytes())
    central_offset = raw.rfind(b"PK\x01\x02")
    # Keep both directory size fields consistent with each other, independently
    # of the uncompressed length that the validator must still count.
    struct.pack_into("<I", raw, central_offset + 24, 1)
    struct.pack_into("<I", raw, local_offset + 22, 1)
    path.write_bytes(raw)
    result = _last(path)
    assert isinstance(result, ParserIssue)
    assert result.code is (IssueCode.ZIP_TOTAL if total else IssueCode.ZIP_PART)


@pytest.mark.parametrize(
    ("member", "xml", "code"),
    [
        ("extra.xml", b"<n>" * 64 + b"</n>" * 64, None),
        ("extra.xml", b"<n>" * 65 + b"</n>" * 65, IssueCode.XML_DEPTH),
        ("extra.xml", b"<!DOCTYPE root><root/>", IssueCode.UNSAFE_CONTENT),
        (
            "extra.xml",
            b'<!DOCTYPE root [<!ENTITY value "data">]><root>&value;</root>',
            IssueCode.UNSAFE_CONTENT,
        ),
        (
            "_rels/extra.xml.rels",
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Target="https://example.invalid" TargetMode="External"/>'
            b"</Relationships>",
            IssueCode.UNSAFE_CONTENT,
        ),
    ],
)
def test_xml_checks_include_auxiliary_parts(
    tmp_path: Path, member: str, xml: bytes, code: IssueCode | None
) -> None:
    path = tmp_path / "workbook.xlsx"
    with ZipFile(path, "w") as archive:
        _add_parts(archive, _parts())
        archive.writestr(member, xml)
    result = _last(path)
    if code is None:
        assert isinstance(result, WorkbookSummary) and not result.blocked
    else:
        assert isinstance(result, ParserIssue) and result.code is code


@pytest.mark.parametrize("damaged", [False, True])
def test_streamed_zip_data_descriptor(tmp_path: Path, damaged: bool) -> None:
    class NonSeekable(BytesIO):
        def seek(self, offset: int, whence: int = 0) -> int:
            raise OSError("Streaming output")

    path = tmp_path / "workbook.xlsx"
    output = NonSeekable()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        _add_parts(archive, _parts())
    raw = bytearray(output.getvalue())
    if damaged:
        descriptor = raw.index(b"PK\x07\x08")
        raw[descriptor + 4] ^= 1
    path.write_bytes(raw)
    result = _last(path)
    if damaged:
        assert isinstance(result, ParserIssue) and result.code is IssueCode.FILE
    else:
        assert isinstance(result, WorkbookSummary) and not result.blocked


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"</x:sheetData>", b"</x:sheetData><x:sheetData/>"),
        (b"<x:v>1000</x:v>", b"<x:v>1000<x:unexpected/></x:v>"),
    ],
)
def test_ambiguous_sheet_structure_cannot_produce_a_valid_book(
    tmp_path: Path, before: bytes, after: bytes
) -> None:
    path = tmp_path / "workbook.xlsx"
    parts = _parts()
    part = "xl/worksheets/sheet1.xml"
    assert before in parts[part]
    parts[part] = parts[part].replace(before, after, 1)
    with ZipFile(path, "w") as archive:
        _add_parts(archive, parts)
    result = _last(path)
    assert isinstance(result, ParserIssue) or (
        isinstance(result, WorkbookSummary) and result.blocked
    )
