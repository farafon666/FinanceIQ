"""Exercise the bounded workbook receiver at the ASGI stream boundary."""

import asyncio
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from starlette.requests import Request
from starlette.types import Message

from financeiq.modules.imports import upload
from financeiq.modules.imports.upload import (
    ImportAdmission,
    UploadError,
    UploadFailure,
    WorkbookStorage,
    receive_workbook,
)
from tests.support.money_manager_xlsx import build_workbook

pytestmark = pytest.mark.asyncio

CONTENT_TYPE = 'multipart/form-data; boundary="financeiq-test"'
OPEN = (
    b"--financeiq-test\r\n"
    b'Content-Disposition: form-data; name="file"; '
    b'filename="../../private.xlsx"\r\n'
    b"Content-Type: application/octet-stream\r\n\r\n"
)
CLOSE = b"\r\n--financeiq-test--\r\n"


async def test_storage_sweeps_orphans_and_keeps_active_and_unmanaged_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "imports"
    storage = WorkbookStorage(root)
    with storage.temporary_workbook() as current:
        current.write_bytes(b"active")
        orphan = root / "financeiq-import-aaaaaaaa"
        orphan.mkdir()
        (orphan / "workbook.xlsx").write_bytes(b"orphan")
        unmanaged = root / "other"
        unmanaged.mkdir()
        (unmanaged / "workbook.xlsx").write_bytes(b"unmanaged")
        assert storage.cleanup_orphans()
        assert not orphan.exists()
        assert current.read_bytes() == b"active"
        assert (unmanaged / "workbook.xlsx").read_bytes() == b"unmanaged"
    assert not current.exists()
    assert storage.cleanup_orphans()


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


def asgi_request(body: AsyncIterator[bytes], length: bytes | None) -> Request:
    async def receive() -> Message:
        data = await anext(body, None)
        if data is None:
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.request", "body": data, "more_body": True}

    headers = [(b"content-type", CONTENT_TYPE.encode())]
    if length is not None:
        headers.append((b"content-length", length))
    return Request({"type": "http", "headers": headers}, receive)


@pytest.mark.parametrize("length", [None, b"1", b"99999999", b"invalid"])
async def test_exact_limit_preserves_xlsx_bytes_and_hash(
    tmp_path: Path, length: bytes | None
) -> None:
    workbook = build_workbook("upload_size_limit")
    request = asgi_request(chunks(OPEN[:4], OPEN[4:], workbook, CLOSE), length)

    before = datetime.now(UTC)
    async with receive_workbook(
        request.headers["content-type"], request.stream(), temp_root=tmp_path
    ) as received:
        assert received.path.read_bytes() == workbook
        assert received.path.is_relative_to(tmp_path)
        assert received.path.name == "workbook.xlsx"
        assert received.byte_size == 10_485_760
        assert received.file_sha256 == sha256(workbook).digest()
        assert before <= received.received_at <= datetime.now(UTC)
        assert received.received_at.tzinfo is UTC
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("length", [None, b"1", b"10485760", b"invalid"])
async def test_one_extra_file_byte_stops_reading(
    tmp_path: Path, length: bytes | None
) -> None:
    workbook = build_workbook("upload_size_exceeded")
    assert len(workbook) == 10_485_761

    async def overflow() -> AsyncIterator[bytes]:
        yield OPEN
        yield workbook[:-1]
        yield workbook[-1:] + CLOSE
        raise AssertionError("the receiver must stop on the extra file byte")

    request = asgi_request(overflow(), length)
    with pytest.raises(UploadError) as failure:
        async with receive_workbook(
            request.headers["content-type"], request.stream(), temp_root=tmp_path
        ):
            pytest.fail("oversized workbook was received")
    assert failure.value.reason is UploadFailure.FILE_TOO_LARGE
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ((OPEN, b"xlsx"), UploadFailure.INVALID_MULTIPART),
        ((OPEN, CLOSE), UploadFailure.EMPTY_FILE),
        (
            (OPEN.replace(b'name="file"', b'name="other"'), b"xlsx", CLOSE),
            UploadFailure.INVALID_MULTIPART,
        ),
        (
            (OPEN, b"xlsx\r\n", OPEN, b"second file", CLOSE),
            UploadFailure.INVALID_MULTIPART,
        ),
        (
            (OPEN[:-2], b"X-Private: " + b"a" * 8192, b"\r\n\r\nxlsx", CLOSE),
            UploadFailure.HEADERS_TOO_LARGE,
        ),
        (
            (OPEN, b"xlsx", CLOSE, b" " * (10_485_760 + 65_536)),
            UploadFailure.BODY_TOO_LARGE,
        ),
    ],
)
async def test_invalid_upload_releases_temporary_storage(
    tmp_path: Path, body: tuple[bytes, ...], reason: UploadFailure
) -> None:
    with pytest.raises(UploadError) as failure:
        async with receive_workbook(CONTENT_TYPE, chunks(*body), temp_root=tmp_path):
            pytest.fail("an invalid multipart message was received")
    assert failure.value.reason is reason
    assert not list(tmp_path.iterdir())


async def test_unsupported_content_type_does_not_read_body(tmp_path: Path) -> None:
    async def unreadable() -> AsyncIterator[bytes]:
        pytest.fail("unsupported content type must be rejected before reading")
        yield b""

    with pytest.raises(UploadError) as failure:
        async with receive_workbook(
            "application/octet-stream", unreadable(), temp_root=tmp_path
        ):
            pytest.fail("accepted an unsupported request type")
    assert failure.value.reason is UploadFailure.UNSUPPORTED_MEDIA_TYPE
    assert not list(tmp_path.iterdir())


async def test_timeout_covers_wait_for_first_body_message(tmp_path: Path) -> None:
    async def stalled() -> AsyncIterator[bytes]:
        await asyncio.Event().wait()
        yield OPEN

    with pytest.raises(UploadError) as failure:
        async with receive_workbook(
            CONTENT_TYPE, stalled(), temp_root=tmp_path, timeout_seconds=0.1
        ):
            pytest.fail("a timed-out upload was received")
    assert failure.value.reason is UploadFailure.TIMEOUT
    assert not list(tmp_path.iterdir())


async def test_timeout_releases_admission_while_write_is_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    release_worker = Event()
    blocker = loop.run_in_executor(None, release_worker.wait, 5)
    admission = ImportAdmission()
    owner = uuid4()
    feed_started = Event()

    def record_feed(form: upload._WorkbookForm, block: bytes) -> None:
        feed_started.set()

    monkeypatch.setattr(upload._WorkbookForm, "feed", record_feed)

    async def receive() -> None:
        with admission.reserve(owner):
            async with receive_workbook(
                CONTENT_TYPE,
                chunks(OPEN, b"file", CLOSE),
                temp_root=tmp_path,
                timeout_seconds=0.1,
            ):
                pytest.fail("a queued upload must time out")

    task = asyncio.create_task(receive())
    try:
        with pytest.raises(UploadError) as failure:
            await asyncio.wait_for(asyncio.shield(task), timeout=2)
        assert failure.value.reason is UploadFailure.TIMEOUT
        assert not list(tmp_path.iterdir())
        with admission.reserve(owner):
            pass
    finally:
        release_worker.set()
        await blocker
        await asyncio.gather(task, return_exceptions=True)
    await loop.run_in_executor(None, lambda: None)
    assert not feed_started.is_set()


async def test_cancellation_waits_for_running_write_before_removing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    release_write = Event()
    write_file = upload._WorkbookForm._write_file

    def held_write(
        form: upload._WorkbookForm, data: bytes, start: int, end: int
    ) -> None:
        write_file(form, data, start, end)
        loop.call_soon_threadsafe(writing.set)
        assert release_write.wait(5)

    monkeypatch.setattr(upload._WorkbookForm, "_write_file", held_write)

    async def receive() -> None:
        async with receive_workbook(
            CONTENT_TYPE, chunks(OPEN, b"file", CLOSE), temp_root=tmp_path
        ):
            pytest.fail("a cancelled upload must stay incomplete")

    task = asyncio.create_task(receive())
    try:
        await asyncio.wait_for(writing.wait(), timeout=2)
        task.cancel()
        done, _ = await asyncio.wait((task,), timeout=0.05)
        assert not done
        assert len(list(tmp_path.glob("*/workbook.xlsx"))) == 1
    finally:
        release_write.set()
        (result,) = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result, asyncio.CancelledError)
    assert not list(tmp_path.iterdir())


async def test_receive_accepts_split_headers_and_closing_boundary(
    tmp_path: Path,
) -> None:
    workbook = b"binary\x00\r\n--financeiq-tesX\xff"
    body = OPEN + workbook + CLOSE
    network_fragments = chunks(*(body[i : i + 1] for i in range(len(body))))
    async with receive_workbook(
        CONTENT_TYPE, network_fragments, temp_root=tmp_path
    ) as received:
        assert received.path.read_bytes() == workbook
        assert received.file_sha256 == sha256(workbook).digest()
    assert not list(tmp_path.iterdir())


async def test_raw_header_limit_counts_leading_spaces(tmp_path: Path) -> None:
    body = chunks(
        OPEN[:-2],
        b"X-First: " + b" " * 4096 + b"1\r\n",
        b"X-Second: " + b" " * 4096 + b"2\r\n\r\n",
        b"file",
        CLOSE,
    )
    with pytest.raises(UploadError) as failure:
        async with receive_workbook(CONTENT_TYPE, body, temp_root=tmp_path):
            pytest.fail("multipart headers with oversized raw bytes were received")
    assert failure.value.reason is UploadFailure.HEADERS_TOO_LARGE
    assert not list(tmp_path.iterdir())


async def test_storage_failure_is_safe_and_does_not_read_body(tmp_path: Path) -> None:
    async def unreadable() -> AsyncIterator[bytes]:
        pytest.fail("storage setup must succeed before reading")
        yield b""

    with pytest.raises(UploadError) as failure:
        async with receive_workbook(
            CONTENT_TYPE, unreadable(), temp_root=tmp_path / "private-root"
        ):
            pytest.fail("received an upload without temporary storage")
    assert failure.value.reason is UploadFailure.STORAGE_ERROR
    assert "private-root" not in str(failure.value)
    assert not list(tmp_path.iterdir())


async def test_disconnect_removes_partial_workbook(tmp_path: Path) -> None:
    messages = iter(
        (
            {"type": "http.request", "body": OPEN + b"partial", "more_body": True},
            {"type": "http.disconnect"},
        )
    )

    async def receive() -> Message:
        return next(messages)

    request = Request({"type": "http"}, receive)
    with pytest.raises(UploadError) as failure:
        async with receive_workbook(CONTENT_TYPE, request.stream(), temp_root=tmp_path):
            pytest.fail("a disconnected upload was received")
    assert failure.value.reason is UploadFailure.DISCONNECTED
    assert not list(tmp_path.iterdir())


async def test_cancelled_upload_releases_partial_file_and_admission(
    tmp_path: Path,
) -> None:
    admission = ImportAdmission()
    owner = uuid4()
    waiting = asyncio.Event()

    async def stalled() -> AsyncIterator[bytes]:
        yield OPEN + b"partial"
        waiting.set()
        await asyncio.Event().wait()

    async def upload() -> None:
        with admission.reserve(owner):
            async with receive_workbook(CONTENT_TYPE, stalled(), temp_root=tmp_path):
                pytest.fail("the cancelled upload must stay incomplete")

    task = asyncio.create_task(upload())
    async with asyncio.timeout(5):
        await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.iterdir())
    with admission.reserve(owner):
        pass


async def test_admission_limits_owner_and_total_while_consumer_uses_result(
    tmp_path: Path,
) -> None:
    admission = ImportAdmission()
    first, second, third = uuid4(), uuid4(), uuid4()
    with admission.reserve(first):
        async with receive_workbook(
            CONTENT_TYPE, chunks(OPEN, b"file", CLOSE), temp_root=tmp_path
        ):
            with pytest.raises(UploadError) as same_owner, admission.reserve(first):
                pytest.fail("the same owner was admitted twice")
            assert same_owner.value.reason is UploadFailure.BUSY
        with admission.reserve(second):
            with pytest.raises(UploadError) as full, admission.reserve(third):
                pytest.fail("a third owner was admitted")
            assert full.value.reason is UploadFailure.BUSY
    with admission.reserve(third):
        pass
