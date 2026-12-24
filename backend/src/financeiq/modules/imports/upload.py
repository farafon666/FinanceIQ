"""Bound the multipart stream and own temporary workbook storage."""

import asyncio
import logging
import os
import re
import stat
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from threading import Lock
from typing import BinaryIO
from uuid import UUID

from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect

from financeiq.modules.imports.limits import WORKBOOK_MAX_BYTES as WORKBOOK_MAX_BYTES

UPLOAD_TIMEOUT_SECONDS = 60
_MULTIPART_HEADER_MAX_BYTES = 8 * 1024
_BODY_MAX_BYTES = WORKBOOK_MAX_BYTES + 64 * 1024
_READ_BLOCK_BYTES = 64 * 1024
_MAX_ACTIVE_IMPORTS = 2
_TEMPORARY_PREFIX = "financeiq-import-"
_TEMPORARY_NAME = re.compile(r"financeiq-import-[a-z0-9_]{8}")
_WORKBOOK_FILENAME = "workbook.xlsx"
_BOUNDARY = re.compile(rb"[0-9A-Za-z'()+_,./:=? -]{0,69}[0-9A-Za-z'()+_,./:=?-]")

# The parser can log characters taken from malformed request data.
_parser_logger = logging.Logger(__name__ + ".multipart")
_parser_logger.addHandler(logging.NullHandler())
_logger = logging.getLogger(__name__)


class UploadFailure(StrEnum):
    BUSY = "import_busy"
    CLEANUP_PENDING = "import_cleanup_pending"
    UNSUPPORTED_MEDIA_TYPE = "unsupported_media_type"
    INVALID_MULTIPART = "invalid_multipart"
    EMPTY_FILE = "empty_file"
    FILE_TOO_LARGE = "file_too_large"
    HEADERS_TOO_LARGE = "multipart_headers_too_large"
    BODY_TOO_LARGE = "upload_body_too_large"
    TIMEOUT = "upload_timeout"
    DISCONNECTED = "upload_disconnected"
    STORAGE_ERROR = "upload_storage_error"


class UploadError(ValueError):
    def __init__(self, reason: UploadFailure) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ReceivedWorkbook:
    path: Path
    byte_size: int
    file_sha256: bytes
    received_at: datetime


class ImportAdmission:
    """Share one registry on the API event loop for the lifetime of the app."""

    def __init__(self) -> None:
        self._active_owners: set[UUID] = set()

    def active_owners(self) -> frozenset[UUID]:
        return frozenset(self._active_owners)

    @contextmanager
    def reserve(self, user_id: UUID) -> Iterator[None]:
        if (
            user_id in self._active_owners
            or len(self._active_owners) >= _MAX_ACTIVE_IMPORTS
        ):
            raise UploadError(UploadFailure.BUSY)
        self._active_owners.add(user_id)
        try:
            yield
        finally:
            self._active_owners.remove(user_id)


class WorkbookStorage:
    """Keep transient workbooks in a stable private root for restart cleanup."""

    def __init__(self, root: Path | None = None) -> None:
        self._configured_root = root
        self._active: set[Path] = set()

    def _root(self) -> Path:
        root = self._configured_root
        getuid: Callable[[], int] | None = getattr(os, "getuid", None)
        uid = getuid() if getuid is not None else None
        if root is None:
            suffix = f"-{uid}" if uid is not None else ""
            root = Path(gettempdir()) / f"financeiq-imports{suffix}"
        root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or root.is_junction()
            or (uid is not None and (info.st_uid != uid or info.st_mode & 0o077))
        ):
            raise OSError("Temporary import storage is unavailable.")
        return root

    @contextmanager
    def temporary_workbook(self) -> Iterator[Path]:
        try:
            temporary = TemporaryDirectory(prefix=_TEMPORARY_PREFIX, dir=self._root())
        except OSError:
            raise UploadError(UploadFailure.STORAGE_ERROR) from None
        directory = Path(temporary.name)
        self._active.add(directory)
        try:
            yield directory / _WORKBOOK_FILENAME
        finally:
            self._active.remove(directory)
            try:
                temporary.cleanup()
            except OSError:
                _logger.error("import_cleanup_error")

    def cleanup_orphans(self) -> bool:
        complete = True
        for directory in self._root().iterdir():
            if directory in self._active or not _TEMPORARY_NAME.fullmatch(
                directory.name
            ):
                continue
            try:
                if (
                    not stat.S_ISDIR(directory.lstat().st_mode)
                    or directory.is_junction()
                ):
                    continue
                (directory / _WORKBOOK_FILENAME).unlink(missing_ok=True)
                directory.rmdir()
            except FileNotFoundError:
                continue
            except OSError:
                complete = False
        return complete


def _multipart_boundary(content_type: str | None) -> bytes:
    if content_type is None or content_type.partition(";")[0].strip().lower() != (
        "multipart/form-data"
    ):
        raise UploadError(UploadFailure.UNSUPPORTED_MEDIA_TYPE)
    if len(content_type) > _MULTIPART_HEADER_MAX_BYTES:
        raise UploadError(UploadFailure.HEADERS_TOO_LARGE)
    try:
        _, options = parse_options_header(content_type)
    except UnicodeError:
        raise UploadError(UploadFailure.INVALID_MULTIPART) from None
    boundary = options.get(b"boundary", b"")
    if _BOUNDARY.fullmatch(boundary) is None:
        raise UploadError(UploadFailure.INVALID_MULTIPART)
    return boundary


class _WorkbookForm:
    def __init__(self, boundary: bytes, sink: BinaryIO) -> None:
        self.byte_size = 0
        self.digest = sha256()
        self.complete = False
        self._sink = sink
        self._saw_part = False
        self._opening = b"--" + boundary + b"\r\n"
        self._prefix: bytearray | None = bytearray()
        self._field = bytearray()
        self._value = bytearray()
        self._disposition: bytes | None = None
        self._parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self._start_part,
                "on_header_field": self._header_field,
                "on_header_value": self._header_value,
                "on_header_end": self._end_header,
                "on_headers_finished": self._require_file_part,
                "on_part_data": self._write_file,
                "on_end": self._complete,
            },
            max_header_size=_MULTIPART_HEADER_MAX_BYTES,
        )
        self._parser.logger = _parser_logger

    def feed(self, block: bytes) -> None:
        prefix = self._prefix
        if prefix is not None:
            # Count raw header bytes, including spaces removed by the parser.
            limit = len(self._opening) + _MULTIPART_HEADER_MAX_BYTES + 2
            previous_size = len(prefix)
            consumed = min(len(block), limit - previous_size)
            prefix.extend(block[:consumed])
            opening_size = min(len(prefix), len(self._opening))
            if prefix[:opening_size] != self._opening[:opening_size]:
                raise UploadError(UploadFailure.INVALID_MULTIPART)
            end = prefix.find(
                b"\r\n\r\n", max(len(self._opening) - 2, previous_size - 3)
            )
            if end < 0:
                if len(prefix) == limit:
                    raise UploadError(UploadFailure.HEADERS_TOO_LARGE)
                return
            self._prefix = None
            self._parser.write(bytes(prefix))
            block = block[consumed:]
        if block:
            self._parser.write(block)

    def _start_part(self) -> None:
        if self._saw_part:
            raise UploadError(UploadFailure.INVALID_MULTIPART)
        self._saw_part = True

    def _header_field(self, data: bytes, start: int, end: int) -> None:
        self._field.extend(memoryview(data)[start:end])

    def _header_value(self, data: bytes, start: int, end: int) -> None:
        self._value.extend(memoryview(data)[start:end])

    def _end_header(self) -> None:
        if self._field.lower() == b"content-disposition":
            if self._disposition is not None:
                raise UploadError(UploadFailure.INVALID_MULTIPART)
            self._disposition = bytes(self._value)
        self._field.clear()
        self._value.clear()

    def _require_file_part(self) -> None:
        kind, options = parse_options_header(self._disposition)
        if (
            kind != b"form-data"
            or options.get(b"name") != b"file"
            or b"filename" not in options
        ):
            raise UploadError(UploadFailure.INVALID_MULTIPART)

    def _write_file(self, data: bytes, start: int, end: int) -> None:
        size = end - start
        if self.byte_size + size > WORKBOOK_MAX_BYTES:
            raise UploadError(UploadFailure.FILE_TOO_LARGE)
        block = memoryview(data)[start:end]
        if self._sink.write(block) != size:
            raise UploadError(UploadFailure.STORAGE_ERROR)
        self.digest.update(block)
        self.byte_size += size

    def _complete(self) -> None:
        self.complete = True


async def _feed(form: _WorkbookForm, block: bytes, deadline: float) -> None:
    loop = asyncio.get_running_loop()
    gate = Lock()
    started = False
    cancelled = False

    def feed() -> None:
        nonlocal started
        with gate:
            if cancelled:
                return
            if loop.time() >= deadline:
                raise TimeoutError
            started = True
        form.feed(block)

    task = asyncio.create_task(asyncio.to_thread(feed))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        with gate:
            if not started:
                cancelled = True
                task.cancel()
                raise
        # A running file write must finish before the handle and directory close.
        while not task.done():
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                continue
        if not task.cancelled():
            task.exception()
        raise


async def _receive_body(
    path: Path, boundary: bytes, body: AsyncIterable[bytes], timeout_seconds: float
) -> ReceivedWorkbook:
    loop = asyncio.get_running_loop()
    expires_at = loop.time() + timeout_seconds
    try:
        async with asyncio.timeout_at(expires_at):
            with path.open("xb", buffering=0) as sink:
                form = _WorkbookForm(boundary, sink)
                body_size = 0
                async for chunk in body:
                    body_size += len(chunk)
                    if body_size > _BODY_MAX_BYTES:
                        raise UploadError(UploadFailure.BODY_TOO_LARGE)
                    for start in range(0, len(chunk), _READ_BLOCK_BYTES):
                        await _feed(
                            form, chunk[start : start + _READ_BLOCK_BYTES], expires_at
                        )
                if loop.time() >= expires_at:
                    raise TimeoutError
                # MultipartParser.finalize() does not verify its terminal state.
                if not form.complete:
                    raise UploadError(UploadFailure.INVALID_MULTIPART)
                if not form.byte_size:
                    raise UploadError(UploadFailure.EMPTY_FILE)
                return ReceivedWorkbook(
                    path, form.byte_size, form.digest.digest(), datetime.now(UTC)
                )
    except TimeoutError:
        raise UploadError(UploadFailure.TIMEOUT) from None
    except ClientDisconnect:
        raise UploadError(UploadFailure.DISCONNECTED) from None
    except MultipartParseError:
        raise UploadError(UploadFailure.INVALID_MULTIPART) from None
    except OSError:
        raise UploadError(UploadFailure.STORAGE_ERROR) from None


@asynccontextmanager
async def receive_workbook(
    content_type: str | None,
    body: AsyncIterable[bytes],
    *,
    temp_root: Path | None = None,
    timeout_seconds: float = UPLOAD_TIMEOUT_SECONDS,
    storage: WorkbookStorage | None = None,
) -> AsyncIterator[ReceivedWorkbook]:
    """Receive the workbook after write authorization and while holding admission."""
    boundary = _multipart_boundary(content_type)
    if storage is not None:
        with storage.temporary_workbook() as path:
            yield await _receive_body(path, boundary, body, timeout_seconds)
        return
    try:
        temporary = TemporaryDirectory(prefix=_TEMPORARY_PREFIX, dir=temp_root)
    except OSError:
        raise UploadError(UploadFailure.STORAGE_ERROR) from None
    with temporary as directory:
        yield await _receive_body(
            Path(directory) / _WORKBOOK_FILENAME, boundary, body, timeout_seconds
        )
