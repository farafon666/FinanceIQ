import asyncio
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import pytest

from financeiq.modules.imports import xlsx_supervisor
from financeiq.modules.imports.upload import (
    ImportAdmission,
    ReceivedWorkbook,
    receive_workbook,
)
from financeiq.modules.imports.xlsx_supervisor import (
    ParseFailure,
    ParseWorkerError,
    parse_received_workbook,
)
from financeiq.modules.imports.xlsx_types import (
    WorkbookMetadata,
    WorkbookRow,
    WorkbookSummary,
)
from tests.support.money_manager_xlsx import build_workbook

_LINUX = pytest.mark.skipif(sys.platform != "linux", reason="Linux worker restrictions")


@pytest.fixture
def received(tmp_path: Path) -> ReceivedWorkbook:
    path = tmp_path / "workbook.xlsx"
    content = build_workbook("approved")
    path.write_bytes(content)
    return ReceivedWorkbook(path, len(content), bytes(32), datetime.now(UTC))


@pytest.mark.asyncio
async def test_supervisor_requires_linux_isolation(
    received: ReceivedWorkbook, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(xlsx_supervisor, "platform", "win32")
    with pytest.raises(ParseWorkerError) as error:
        async with parse_received_workbook(received):
            pytest.fail("Parsing started without Linux isolation")
    assert error.value.reason is ParseFailure.RESTRICTIONS


@pytest.mark.asyncio
@_LINUX
async def test_worker_streams_the_approved_workbook(received: ReceivedWorkbook) -> None:
    async with parse_received_workbook(received) as events:
        metadata, *rows, summary = [event async for event in events]
    assert metadata == WorkbookMetadata(date_system="1900")
    assert len(rows) == 6
    assert summary == WorkbookSummary(source_rows=6, movements=7, blocked=False)


@pytest.mark.asyncio
@_LINUX
async def test_worker_streams_a_full_book_of_transfers(
    received: ReceivedWorkbook,
) -> None:
    content = build_workbook("movement_count_limit")
    received.path.write_bytes(content)
    workbook = ReceivedWorkbook(
        received.path, len(content), received.file_sha256, received.received_at
    )
    rows = 0
    async with parse_received_workbook(workbook) as events:
        async for event in events:
            if isinstance(event, WorkbookSummary):
                assert event == WorkbookSummary(
                    source_rows=10_000, movements=20_000, blocked=False
                )
                break
            if isinstance(event, WorkbookRow):
                rows += 1
        else:
            pytest.fail("No completed summary")
    assert rows == 10_000


@pytest.mark.asyncio
@_LINUX
async def test_deadline_kills_and_reaps_even_without_reading(
    received: ReceivedWorkbook, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = asyncio.create_subprocess_exec
    children: list[asyncio.subprocess.Process] = []

    async def hang(*_args: str, **_kwargs: object) -> asyncio.subprocess.Process:
        child = await launch(sys.executable, "-c", "import time; time.sleep(60)")
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", hang)
    stopped_before_leaving = False
    with pytest.raises(ParseWorkerError) as error:
        async with parse_received_workbook(received, deadline=monotonic() + 0.75):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.wait_for(children[0].wait(), 2)
                stopped_before_leaving = True

    assert error.value.reason is ParseFailure.TIMEOUT
    assert stopped_before_leaving
    assert len(children) == 1 and children[0].returncode is not None


@pytest.mark.asyncio
@_LINUX
async def test_cancellation_reaps_worker_before_upload_and_admission_are_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = asyncio.create_subprocess_exec
    admission, owner = ImportAdmission(), uuid4()
    started = asyncio.Event()
    paths: list[Path] = []
    children: list[asyncio.subprocess.Process] = []

    async def hang(*_args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        child = await launch(
            sys.executable, "-c", "import time; time.sleep(60)", **kwargs
        )
        children.append(child)
        started.set()
        return child

    async def body() -> AsyncIterator[bytes]:
        yield b'--test\r\nContent-Disposition: form-data; name="file"; filename="workbook.xlsx"\r\n\r\n'
        yield build_workbook("approved")
        yield b"\r\n--test--\r\n"

    async def run() -> None:
        with admission.reserve(owner):
            async with receive_workbook(
                "multipart/form-data; boundary=test", body(), temp_root=tmp_path
            ) as workbook:
                paths.append(workbook.path)
                try:
                    async with parse_received_workbook(workbook) as events:
                        await anext(events)
                finally:
                    assert workbook.path.exists()
                    assert children[0].returncode is not None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", hang)
    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(paths) == 1 and not paths[0].exists()
    with admission.reserve(owner):
        pass


@pytest.mark.asyncio
@_LINUX
async def test_worker_reaches_real_memory_limit_without_credentials(
    received: ReceivedWorkbook, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = asyncio.create_subprocess_exec
    monkeypatch.setenv("FINANCEIQ_TEST_CREDENTIAL", "marker")
    script = """
import os
import resource
from datetime import date
from pathlib import Path
from financeiq.modules.imports import xlsx_parser, xlsx_worker

def consume_memory(*args, **kwargs):
    assert resource.getrlimit(resource.RLIMIT_AS) == (512 * 1024**2,) * 2
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
    assert "FINANCEIQ_TEST_CREDENTIAL" not in os.environ
    bytearray(1024**3)
    raise AssertionError("Linux did not enforce the limit")

xlsx_parser.parse_workbook = consume_memory
raise SystemExit(xlsx_worker.main(Path("unused"), date(2026, 10, 5)))
"""

    async def consume_memory(*_args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        return await launch(sys.executable, "-I", "-B", "-c", script, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", consume_memory)
    with pytest.raises(ParseWorkerError) as error:
        async with parse_received_workbook(received) as events:
            await anext(events)
    assert error.value.reason is ParseFailure.MEMORY


@pytest.mark.asyncio
@_LINUX
async def test_terminal_message_is_not_delivered_on_worker_crash(
    received: ReceivedWorkbook, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = asyncio.create_subprocess_exec
    metadata = WorkbookMetadata(date_system="1900")
    summary = WorkbookSummary(source_rows=0, movements=0, blocked=True)
    script = (
        f"import sys; print({metadata.model_dump_json()!r}, flush=True); "
        f"print({summary.model_dump_json()!r}, flush=True); sys.exit(1)"
    )

    async def crash(*_args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        return await launch(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", crash)
    with pytest.raises(ParseWorkerError) as error:
        async with parse_received_workbook(received) as events:
            assert await anext(events) == metadata
            await anext(events)
    assert error.value.reason is ParseFailure.WORKER


@pytest.mark.asyncio
@_LINUX
@pytest.mark.parametrize("metadata_count", [0, 2])
async def test_worker_must_send_one_date_system_before_completion(
    received: ReceivedWorkbook,
    monkeypatch: pytest.MonkeyPatch,
    metadata_count: int,
) -> None:
    launch = asyncio.create_subprocess_exec
    metadata = WorkbookMetadata(date_system="1900")
    summary = WorkbookSummary(source_rows=0, movements=0, blocked=True)
    lines = [metadata.model_dump_json()] * metadata_count + [summary.model_dump_json()]
    payload = "\n".join(lines)

    async def invalid_protocol(
        *_args: str, **kwargs: Any
    ) -> asyncio.subprocess.Process:
        return await launch(sys.executable, "-c", f"print({payload!r})", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", invalid_protocol)
    with pytest.raises(ParseWorkerError) as error:
        async with parse_received_workbook(received) as events:
            async for event in events:
                assert event == metadata
    assert error.value.reason is ParseFailure.WORKER
