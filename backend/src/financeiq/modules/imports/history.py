"""Paginated metadata and saved results for the owner's import history."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, Field, JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.api.pagination import ScopedCursor, cursor_scope, read_list_cursor
from financeiq.db.session import transaction
from financeiq.modules.imports import history_repository
from financeiq.modules.imports.attempt_status import (
    PreviewStatus,
    effective_attempt_status,
)
from financeiq.modules.imports.history_repository import AttemptRow, CancellationRow


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_utc)]


class ImportAttemptSummary(BaseModel):
    batch_id: UUID
    attempt_id: UUID
    attempt_number: int
    status: PreviewStatus
    received_at: UtcDatetime
    expires_at: UtcDatetime
    source_row_count: int | None
    movement_count: int | None
    error_code: str | None
    accepted_at: UtcDatetime | None
    cancellation_id: UUID | None


class ImportBatchSummary(BaseModel):
    batch_id: UUID
    created_at: UtcDatetime
    source_code: str
    format_code: str
    byte_size: int
    latest_attempt: ImportAttemptSummary | None


class ImportBatchPage(BaseModel):
    items: list[ImportBatchSummary]
    next_cursor: str | None


class ImportAttemptPage(BaseModel):
    items: list[ImportAttemptSummary]
    next_cursor: str | None


class ImportAttemptDetail(ImportAttemptSummary):
    accepted_result: dict[str, JsonValue] | None


class ImportCancellationDetail(BaseModel):
    batch_id: UUID
    attempt_id: UUID
    cancellation_id: UUID
    status: Literal["cancelled"] = "cancelled"
    cancelled_at: UtcDatetime
    reason: str
    result: dict[str, JsonValue]


class ImportHistoryNotFound(LookupError):
    pass


class _BatchCursor(ScopedCursor):
    created_at: UtcDatetime
    id: UUID


class _AttemptCursor(ScopedCursor):
    attempt_number: Annotated[int, Field(gt=0)]


def _summarize(row: AttemptRow) -> ImportAttemptSummary:
    attempt, expired, accepted_at, cancellation_id = row
    return ImportAttemptSummary(
        batch_id=attempt.batch_id,
        attempt_id=attempt.id,
        attempt_number=attempt.attempt_number,
        status=effective_attempt_status(attempt.status, expired=expired),
        received_at=attempt.received_at,
        expires_at=attempt.expires_at,
        source_row_count=attempt.source_row_count,
        movement_count=attempt.movement_count,
        error_code=attempt.error_code,
        accepted_at=accepted_at,
        cancellation_id=cancellation_id,
    )


async def list_batches(
    session: AsyncSession, user_id: UUID, cursor: str | None, limit: int
) -> ImportBatchPage:
    scope = cursor_scope("import_batches", str(user_id), "created_at DESC, id ASC")
    position = read_list_cursor(cursor, _BatchCursor, scope)
    async with transaction(session, read_only_snapshot=True):
        batches = await history_repository.list_batches(
            session,
            user_id,
            after=(position.created_at, position.id) if position else None,
            limit=limit + 1,
        )
        page = batches[:limit]
        latest = await history_repository.latest_attempts(
            session, user_id, [batch.id for batch in page]
        )
        return ImportBatchPage(
            items=[
                ImportBatchSummary(
                    batch_id=batch.id,
                    created_at=batch.created_at,
                    source_code=batch.source_code,
                    format_code=batch.format_code,
                    byte_size=batch.byte_size,
                    latest_attempt=(
                        _summarize(latest[batch.id]) if batch.id in latest else None
                    ),
                )
                for batch in page
            ],
            next_cursor=(
                _BatchCursor(
                    scope=scope, created_at=page[-1].created_at, id=page[-1].id
                ).encode()
                if len(batches) > limit
                else None
            ),
        )


async def list_attempts(
    session: AsyncSession, user_id: UUID, batch_id: UUID, cursor: str | None, limit: int
) -> ImportAttemptPage:
    scope = cursor_scope(
        "import_attempts", str(user_id), str(batch_id), "attempt_number DESC"
    )
    async with transaction(session, read_only_snapshot=True):
        if not await history_repository.batch_exists(session, user_id, batch_id):
            raise ImportHistoryNotFound
        position = read_list_cursor(cursor, _AttemptCursor, scope)
        attempts = await history_repository.list_attempts(
            session,
            user_id,
            batch_id,
            after=position.attempt_number if position else None,
            limit=limit + 1,
        )
        items = [_summarize(row) for row in attempts[:limit]]
        return ImportAttemptPage(
            items=items,
            next_cursor=(
                _AttemptCursor(
                    scope=scope, attempt_number=items[-1].attempt_number
                ).encode()
                if len(attempts) > limit
                else None
            ),
        )


async def read_attempt(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> ImportAttemptDetail:
    async with transaction(session, read_only_snapshot=True):
        row = await history_repository.read_attempt(session, user_id, attempt_id)
        if row is None:
            raise ImportHistoryNotFound
        attempt, expired, accepted_at, cancellation_id, result = row
        summary = _summarize((attempt, expired, accepted_at, cancellation_id))
        return ImportAttemptDetail(**summary.model_dump(), accepted_result=result)


async def read_cancellation(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> ImportCancellationDetail:
    async with transaction(session, read_only_snapshot=True):
        row = await history_repository.read_cancellation(session, user_id, attempt_id)
        if row is None:
            raise ImportHistoryNotFound
        return cancellation_detail(attempt_id, row)


def cancellation_detail(
    attempt_id: UUID, row: CancellationRow
) -> ImportCancellationDetail:
    assert row.reason is not None
    return ImportCancellationDetail(
        batch_id=row.batch_id,
        attempt_id=attempt_id,
        cancellation_id=row.cancellation_id,
        cancelled_at=row.cancelled_at,
        reason=row.reason,
        result=row.result,
    )
