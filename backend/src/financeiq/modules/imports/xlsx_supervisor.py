"""Run untrusted workbook parsing in a restricted Linux process."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime
from enum import StrEnum
from sys import executable, platform
from time import monotonic
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter

from financeiq.modules.imports.limits import (
    PREVIEW_TIMEOUT_SECONDS,
    WORKBOOK_MAX_SOURCE_ROWS,
)
from financeiq.modules.imports.upload import ReceivedWorkbook
from financeiq.modules.imports.xlsx_types import (
    ParserIssue,
    WorkbookEvent,
    WorkbookMetadata,
    WorkbookRow,
    WorkbookSummary,
)
from financeiq.modules.imports.xlsx_worker import MEMORY_EXIT, RESTRICTIONS_EXIT

_IPC_MAX_LINE = 1024**2
_EVENT = TypeAdapter(WorkbookEvent)


class ParseFailure(StrEnum):
    TIMEOUT = "parse_timeout"
    MEMORY = "parse_memory_limit"
    RESTRICTIONS = "parse_isolation_unavailable"
    WORKER = "parse_worker_failed"


class ParseWorkerError(RuntimeError):
    def __init__(self, reason: ParseFailure) -> None:
        super().__init__(reason.value)
        self.reason = reason


async def _read_events(
    process: asyncio.subprocess.Process, deadline: float
) -> AsyncGenerator[WorkbookEvent]:
    assert process.stdout is not None
    terminal: WorkbookSummary | ParserIssue | None = None
    metadata_seen = False
    source_rows = 0
    while True:
        if monotonic() >= deadline:
            raise ParseWorkerError(ParseFailure.TIMEOUT)
        try:
            line = await process.stdout.readline()
            if not line.endswith(b"\n"):
                truncated = bool(line)
                break
            if terminal is not None:
                raise ParseWorkerError(ParseFailure.WORKER)
            event = _EVENT.validate_json(line)
        except OSError, ValueError:
            raise ParseWorkerError(ParseFailure.WORKER) from None
        if isinstance(event, WorkbookMetadata):
            if metadata_seen:
                raise ParseWorkerError(ParseFailure.WORKER)
            metadata_seen = True
            yield event
        elif isinstance(event, WorkbookRow):
            source_rows += 1
            if not metadata_seen or source_rows > WORKBOOK_MAX_SOURCE_ROWS:
                raise ParseWorkerError(ParseFailure.WORKER)
            yield event
        else:
            terminal = event
    exit_code = await process.wait()
    if monotonic() >= deadline:
        raise ParseWorkerError(ParseFailure.TIMEOUT)
    if exit_code == MEMORY_EXIT:
        raise ParseWorkerError(ParseFailure.MEMORY)
    if exit_code == RESTRICTIONS_EXIT:
        raise ParseWorkerError(ParseFailure.RESTRICTIONS)
    if (
        exit_code
        or truncated
        or terminal is None
        or (
            isinstance(terminal, WorkbookSummary)
            and (not metadata_seen or terminal.source_rows != source_rows)
        )
    ):
        raise ParseWorkerError(ParseFailure.WORKER)
    yield terminal


def _kill_running(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass


async def _reap(startup: asyncio.Task[asyncio.subprocess.Process]) -> None:
    try:
        process = await startup
    except OSError:
        return
    _kill_running(process)
    if process.stdout is not None:
        # A full pipe can keep asyncio waiting for the subprocess transport.
        while await process.stdout.read(64 * 1024):
            pass
    await process.wait()


async def _finish_process(startup: asyncio.Task[asyncio.subprocess.Process]) -> None:
    cleanup = asyncio.create_task(_reap(startup))
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError


@asynccontextmanager
async def parse_received_workbook(
    workbook: ReceivedWorkbook, *, deadline: float | None = None
) -> AsyncIterator[AsyncIterator[WorkbookEvent]]:
    """Consume events inside the upload and admission contexts.

    A deadline supplied by the preview flow is an absolute monotonic time.
    """
    if platform != "linux":
        raise ParseWorkerError(ParseFailure.RESTRICTIONS)
    now = monotonic()
    limit = now + PREVIEW_TIMEOUT_SECONDS
    if deadline is not None:
        limit = min(limit, deadline)
    if limit <= now:
        raise ParseWorkerError(ParseFailure.TIMEOUT)
    timer = asyncio.timeout(limit - now)
    startup: asyncio.Task[asyncio.subprocess.Process] | None = None
    stop_at_deadline: asyncio.TimerHandle | None = None
    try:
        async with timer:
            today = datetime.now(UTC).astimezone(ZoneInfo("Europe/Saratov")).date()
            startup = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    executable,
                    "-I",
                    "-B",
                    "-m",
                    "financeiq.modules.imports.xlsx_worker",
                    str(workbook.path),
                    today.isoformat(),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env={},
                    limit=_IPC_MAX_LINE,
                )
            )
            try:
                process = await asyncio.shield(startup)
            except OSError:
                raise ParseWorkerError(ParseFailure.WORKER) from None
            stop_at_deadline = asyncio.get_running_loop().call_later(
                limit - monotonic(), _kill_running, process
            )
            async with aclosing(_read_events(process, limit)) as events:
                yield events
            if timer.expired() or monotonic() >= limit:
                raise ParseWorkerError(ParseFailure.TIMEOUT)
    except TimeoutError:
        if not timer.expired():
            raise
        raise ParseWorkerError(ParseFailure.TIMEOUT) from None
    finally:
        if stop_at_deadline is not None:
            stop_at_deadline.cancel()
        if startup is not None:
            await _finish_process(startup)
