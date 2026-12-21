"""Read the ZIP and XML parts of the supported XLSX package with bounded output."""

import os
import struct
import zlib
from collections.abc import Iterable, Iterator
from pathlib import PurePosixPath
from typing import BinaryIO, Never
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from financeiq.modules.imports.limits import WORKBOOK_MAX_BYTES
from financeiq.modules.imports.xlsx_types import IssueCode, ParserIssue

_BLOCK = 64 * 1024
_LOCAL_HEADER = struct.Struct("<4s5H3I2H")
_ZIP_MAX_PART = 50 * 1024**2
_ZIP_MAX_TOTAL = 100 * 1024**2
_ZIP_MAX_ENTRIES = 1_000
_XML_MAX_DEPTH = 64

CONTENT_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
PACKAGE_RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
OFFICE_RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WORKBOOK_XML_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)


class InvalidWorkbook(ValueError):
    def __init__(self, issue: ParserIssue) -> None:
        super().__init__(issue.code.value)
        self.issue = issue


def reject(code: IssueCode = IssueCode.FILE) -> Never:
    raise InvalidWorkbook(ParserIssue(code=code))


def _read_exact(handle: BinaryIO, size: int) -> bytes:
    data = handle.read(size)
    if len(data) != size:
        reject()
    return data


def _check_descriptor(handle: BinaryIO, info: ZipInfo, *, zip64: bool) -> None:
    layout = struct.Struct("<IQQ" if zip64 else "<III")
    expected = (info.CRC, info.compress_size, info.file_size)
    data = _read_exact(handle, layout.size)
    if layout.unpack(data) == expected:
        return
    if data.startswith(b"PK\x07\x08"):
        if layout.unpack(data[4:] + _read_exact(handle, 4)) == expected:
            return
    reject()


def _payload(handle: BinaryIO, info: ZipInfo) -> Iterator[bytes]:
    handle.seek(info.header_offset)
    signature, _, flags, method, _, _, crc, compressed, size, name_len, extra_len = (
        _LOCAL_HEADER.unpack(_read_exact(handle, _LOCAL_HEADER.size))
    )
    if (
        signature != b"PK\x03\x04"
        or flags != info.flag_bits
        or method != info.compress_type
    ):
        reject()
    if not flags & 8 and (
        crc != info.CRC
        or compressed not in (info.compress_size, 0xFFFFFFFF)
        or size not in (info.file_size, 0xFFFFFFFF)
    ):
        reject()
    handle.seek(name_len + extra_len, os.SEEK_CUR)
    remaining = info.compress_size
    if method == ZIP_STORED:
        while remaining:
            data = _read_exact(handle, min(remaining, _BLOCK))
            remaining -= len(data)
            yield data
    else:
        inflater = zlib.decompressobj(-zlib.MAX_WBITS)
        data = b""
        while not inflater.eof:
            if not data and remaining:
                data = _read_exact(handle, min(remaining, _BLOCK))
                remaining -= len(data)
            result = inflater.decompress(data, _BLOCK)
            if not result and not data and not inflater.eof:
                reject()
            if result:
                yield result
            data = inflater.unconsumed_tail
        if remaining or inflater.unused_data:
            reject()
    if flags & 8:
        _check_descriptor(handle, info, zip64=0xFFFFFFFF in (compressed, size))


def _part_name(name: str) -> str:
    if (
        not name
        or "\\" in name
        or "\x00" in name
        or any(piece in {"", ".", ".."} for piece in name.removesuffix("/").split("/"))
    ):
        reject()
    return name.lower()


def _resolve_part(source: str, target: str) -> str:
    if (
        not target
        or any(char in target for char in "\\:#?\x00")
        or target.startswith("//")
    ):
        reject()
    parts = [] if target.startswith("/") else source.split("/")[:-1]
    for piece in target.removeprefix("/").split("/"):
        if piece == "..":
            if not parts:
                reject()
            parts.pop()
        elif piece != ".":
            parts.append(piece)
    return _part_name("/".join(parts))


def _tag(name: str) -> str:
    return "{" + name if "}" in name else name


def xml_records(
    chunks: Iterable[bytes],
    root: str | None,
    *paths: tuple[str, ...],
    unique_children: tuple[str, ...] = (),
) -> Iterator[Element]:
    """Keep only selected subtrees. Other XML still receives all safety checks."""
    parser = expat.ParserCreate(namespace_separator="}")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    stack: list[str] = []
    seen: set[str] = set()
    records: list[Element] = []
    builder: TreeBuilder | None = None
    capture_depth = 0

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal builder, capture_depth
        tag = _tag(name)
        if not stack and root is not None and tag != root:
            reject()
        if len(stack) == 1 and tag in unique_children:
            if tag in seen:
                reject()
            seen.add(tag)
        stack.append(tag)
        if len(stack) > _XML_MAX_DEPTH:
            reject(IssueCode.XML_DEPTH)
        if builder is None and tuple(stack[1:]) in paths:
            builder = TreeBuilder()
            capture_depth = len(stack)
        if builder is not None:
            builder.start(tag, {_tag(key): value for key, value in attributes.items()})

    def end(name: str) -> None:
        nonlocal builder
        if builder is not None:
            builder.end(_tag(name))
            if len(stack) == capture_depth:
                records.append(builder.close())
                builder = None
        stack.pop()

    def text(data: str) -> None:
        if builder is not None:
            builder.data(data)

    def forbidden(*_args: object) -> Never:
        reject(IssueCode.UNSAFE_CONTENT)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = forbidden
    parser.ExternalEntityRefHandler = forbidden
    for chunk in chunks:
        parser.Parse(chunk, False)
        yield from records
        records.clear()
    parser.Parse(b"", True)
    yield from records


class XlsxPackage:
    def __init__(self, handle: BinaryIO, archive: ZipFile) -> None:
        self._handle = handle
        self._archive = archive
        entries = archive.infolist()
        if len(entries) > _ZIP_MAX_ENTRIES:
            reject(IssueCode.ZIP_ENTRIES)
        self._parts: dict[str, ZipInfo] = {}
        self._read: set[str] = set()
        self._total = 0
        for info in entries:
            name = _part_name(info.orig_filename)
            if name in self._parts:
                reject()
            if info.flag_bits & 0x41:
                reject(IssueCode.UNSAFE_CONTENT)
            if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                reject()
            if info.file_size > _ZIP_MAX_PART:
                reject(IssueCode.ZIP_PART)
            self._parts[name] = info
        if sum(info.file_size for info in entries) > _ZIP_MAX_TOTAL:
            reject(IssueCode.ZIP_TOTAL)
        self._types: dict[str, str] = {}
        self._defaults: dict[str, str] = {}
        for node in self.xml(
            "[content_types].xml",
            CONTENT_TYPES + "Types",
            (CONTENT_TYPES + "Override",),
            (CONTENT_TYPES + "Default",),
        ):
            content_type = node.attrib.get("ContentType", "").lower()
            if "macroenabled" in content_type or "vbaproject" in content_type:
                reject(IssueCode.UNSAFE_CONTENT)
            if node.tag == CONTENT_TYPES + "Override":
                part = node.attrib.get("PartName", "")
                if not part.startswith("/"):
                    reject()
                key = _part_name(part[1:])
                types = self._types
            else:
                key = node.attrib.get("Extension", "").lower()
                types = self._defaults
            if not key or not content_type or key in types:
                reject()
            types[key] = content_type

    def _chunks(self, name: str) -> Iterator[bytes]:
        if name in self._read or name not in self._parts:
            reject()
        self._read.add(name)
        info = self._parts[name]
        # ZipFile validates local name and overlapping parts. Read the payload
        # separately because ZipExtFile bounds output by the declared size.
        with self._archive.open(info):
            pass
        size = checksum = 0
        for data in _payload(self._handle, info):
            size += len(data)
            self._total += len(data)
            if size > _ZIP_MAX_PART:
                reject(IssueCode.ZIP_PART)
            if self._total > _ZIP_MAX_TOTAL:
                reject(IssueCode.ZIP_TOTAL)
            checksum = zlib.crc32(data, checksum)
            yield data
        if size != info.file_size or checksum != info.CRC:
            reject()

    def content_type(self, name: str) -> str:
        return self._types.get(name) or self._defaults.get(name.rsplit(".", 1)[-1], "")

    def xml(
        self,
        name: str,
        root: str | None,
        *paths: tuple[str, ...],
        unique_children: tuple[str, ...] = (),
    ) -> Iterator[Element]:
        return xml_records(
            self._chunks(name), root, *paths, unique_children=unique_children
        )

    def relationships(self, source: str) -> dict[str, tuple[str, str]]:
        if source:
            path = PurePosixPath(source)
            name = str(path.parent / "_rels" / (path.name + ".rels"))
        else:
            name = "_rels/.rels"
        relationships = self._relationship_nodes(name)
        result: dict[str, tuple[str, str]] = {}
        for node in relationships:
            key = node.attrib.get("Id", "")
            relation_type = node.attrib.get("Type", "")
            target = _resolve_part(source, node.attrib.get("Target", ""))
            if (
                not key
                or not relation_type
                or key in result
                or target not in self._parts
            ):
                reject()
            result[key] = (relation_type, target)
        return result

    def _relationship_nodes(self, name: str) -> Iterator[Element]:
        for node in self.xml(
            name, PACKAGE_RELS + "Relationships", (PACKAGE_RELS + "Relationship",)
        ):
            if node.attrib.get("TargetMode", "Internal") != "Internal":
                reject(IssueCode.UNSAFE_CONTENT)
            yield node

    def finish(self) -> None:
        for name in self._parts:
            if name in self._read:
                continue
            content_type = self.content_type(name)
            if name.endswith(".rels"):
                for _ in self._relationship_nodes(name):
                    pass
            elif name.endswith(".xml") or content_type.endswith(("+xml", "/xml")):
                for _ in self.xml(name, None):
                    pass
            else:
                for _chunk in self._chunks(name):
                    pass


def check_input(handle: BinaryIO) -> None:
    if os.fstat(handle.fileno()).st_size > WORKBOOK_MAX_BYTES:
        reject(IssueCode.FILE_SIZE)
    if handle.read(4) != b"PK\x03\x04":
        reject(IssueCode.FORMAT)
