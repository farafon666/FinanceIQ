"""Stream one parsed workbook into provisional storage without publishing preview."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from math import ceil
from time import monotonic
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import RetryableDatabaseError
from financeiq.db.session import session_scope, transaction
from financeiq.modules.imports.limits import PREVIEW_TIMEOUT_SECONDS
from financeiq.modules.imports.models import ImportAttempt
from financeiq.modules.imports.normalization import StagedRow, normalize_workbook_row
from financeiq.modules.imports.staging_repository import (
    StagingConflict,
    check_workbook_identity,
    insert_staged_rows,
    lock_staging_attempt,
    staging_counts,
)
from financeiq.modules.imports.upload import ReceivedWorkbook
from financeiq.modules.imports.xlsx_supervisor import (
    ParseFailure,
    ParseWorkerError,
    parse_received_workbook,
)
from financeiq.modules.imports.xlsx_types import (
    ExcelDateSystem,
    ParserIssue,
    WorkbookMetadata,
    WorkbookRow,
    WorkbookSummary,
)

_ROWS_PER_WRITE = 256


@dataclass(slots=True)
class _Staging:
    session: AsyncSession
    user_id: UUID
    attempt_id: UUID
    deadline: float
    date_system: ExcelDateSystem | None = None

    async def write(self, command: Callable[[ImportAttempt], Awaitable[None]]) -> None:
        async def write_once() -> None:
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                raise ParseWorkerError(ParseFailure.TIMEOUT)
            async with transaction(self.session):
                await self.session.execute(
                    text(
                        "SELECT set_config('statement_timeout', :timeout, true), "
                        "set_config('lock_timeout', :timeout, true)"
                    ),
                    {"timeout": f"{ceil(remaining * 1000)}ms"},
                )
                attempt = await lock_staging_attempt(
                    self.session, self.user_id, self.attempt_id
                )
                if attempt.excel_date_system != self.date_system:
                    raise StagingConflict()
                await command(attempt)

        try:
            await write_once()
        except RetryableDatabaseError:
            await write_once()

    async def consume(
        self, workbook: ReceivedWorkbook
    ) -> WorkbookSummary | ParserIssue:
        async def check_identity(attempt: ImportAttempt) -> None:
            await check_workbook_identity(self.session, attempt, workbook)

        rows: list[StagedRow] = []

        async def save_rows(attempt: ImportAttempt) -> None:
            await insert_staged_rows(self.session, attempt, rows)

        await self.write(check_identity)
        terminal: WorkbookSummary | ParserIssue | None = None
        async with parse_received_workbook(workbook, deadline=self.deadline) as events:
            async for event in events:
                if isinstance(event, WorkbookMetadata):
                    await self.save_date_system(event.date_system)
                elif isinstance(event, WorkbookRow):
                    rows.append(normalize_workbook_row(event))
                    if len(rows) == _ROWS_PER_WRITE:
                        await self.write(save_rows)
                        rows.clear()
                else:
                    terminal = event

        if terminal is None:
            raise ParseWorkerError(ParseFailure.WORKER)
        if rows:
            await self.write(save_rows)
        await self.finish(terminal)
        return terminal

    async def save_date_system(self, date_system: ExcelDateSystem) -> None:
        async def save(attempt: ImportAttempt) -> None:
            attempt.excel_date_system = date_system

        await self.write(save)
        self.date_system = date_system

    async def finish(self, result: WorkbookSummary | ParserIssue) -> None:
        async def save(attempt: ImportAttempt) -> None:
            if isinstance(result, ParserIssue):
                attempt.status = "rejected"
                attempt.error_code = result.code.value
                return
            counts = await staging_counts(self.session, attempt)
            if counts != (result.source_rows, result.movements):
                raise ParseWorkerError(ParseFailure.WORKER)
            attempt.source_row_count, attempt.movement_count = counts

        await self.write(save)


async def stage_workbook(
    sessions: Callable[[], AsyncSession],
    workbook: ReceivedWorkbook,
    *,
    user_id: UUID,
    attempt_id: UUID,
    deadline: float,
) -> WorkbookSummary | ParserIssue:
    """Stage a fresh attempt inside the caller's upload and admission contexts."""
    now = monotonic()
    limit = min(deadline, now + PREVIEW_TIMEOUT_SECONDS)
    if limit <= now:
        raise ParseWorkerError(ParseFailure.TIMEOUT)
    timer = asyncio.timeout(limit - now)
    try:
        async with timer, session_scope(sessions) as session:
            return await _Staging(session, user_id, attempt_id, limit).consume(workbook)
    except TimeoutError:
        if not timer.expired():
            raise
        raise ParseWorkerError(ParseFailure.TIMEOUT) from None
