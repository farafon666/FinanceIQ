"""Persistence for an existing, owner-scoped import attempt."""

from uuid import UUID, uuid4

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner, lock_financial_rows
from financeiq.modules.imports.models import (
    ImportAccountMapping,
    ImportAttempt,
    ImportBatch,
    ImportMovement,
    ImportRow,
)
from financeiq.modules.imports.normalization import StagedRow
from financeiq.modules.imports.upload import ReceivedWorkbook


class StagingConflict(LookupError):
    def __init__(self) -> None:
        super().__init__("Import attempt is unavailable for staging.")


async def lock_staging_attempt(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> ImportAttempt:
    await lock_financial_owner(session, user_id)
    scope = (ImportAttempt.user_id == user_id, ImportAttempt.id == attempt_id)
    batch_id = await session.scalar(select(ImportAttempt.batch_id).where(*scope))
    if batch_id is None:
        raise StagingConflict()
    await lock_financial_rows(
        session, user_id, batch_ids=(batch_id,), attempt_ids=(attempt_id,)
    )
    attempt = await session.scalar(
        select(ImportAttempt)
        .where(
            *scope,
            ImportAttempt.status == "processing",
            ImportAttempt.content_present,
            ImportAttempt.expires_at > func.clock_timestamp(),
            ImportAttempt.source_row_count.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    if attempt is None:
        raise StagingConflict()
    return attempt


async def check_workbook_identity(
    session: AsyncSession, attempt: ImportAttempt, workbook: ReceivedWorkbook
) -> None:
    matching_batch = await session.scalar(
        select(ImportBatch.id).where(
            ImportBatch.user_id == attempt.user_id,
            ImportBatch.id == attempt.batch_id,
            ImportBatch.file_sha256 == workbook.file_sha256,
            ImportBatch.byte_size == workbook.byte_size,
        )
    )
    if matching_batch is None or attempt.received_at != workbook.received_at:
        raise StagingConflict()


async def insert_staged_rows(
    session: AsyncSession, attempt: ImportAttempt, rows: list[StagedRow]
) -> None:
    scope = {"user_id": attempt.user_id, "attempt_id": attempt.id}
    names = {movement.source_account_name for row in rows for movement in row.movements}
    existing = await session.execute(
        select(ImportAccountMapping.source_account_name, ImportAccountMapping.id).where(
            ImportAccountMapping.user_id == attempt.user_id,
            ImportAccountMapping.attempt_id == attempt.id,
            ImportAccountMapping.source_account_name.in_(names),
        )
    )
    mappings = {name: identity for name, identity in existing}
    missing = {name: uuid4() for name in names - mappings.keys()}
    if missing:
        await session.execute(
            insert(ImportAccountMapping),
            [
                {**scope, "id": identity, "source_account_name": name}
                for name, identity in missing.items()
            ],
        )
        mappings.update(missing)

    source_rows: list[dict[str, object]] = []
    movements: list[dict[str, object]] = []
    for row in rows:
        row_id = uuid4()
        source_rows.append(
            {
                **scope,
                "id": row_id,
                "sheet_name": row.sheet_name,
                "row_number": row.row_number,
                "source_values": row.source_values,
                "raw_payload": row.raw_payload,
                "validation_errors": row.validation_errors,
            }
        )
        movements.extend(
            {
                **scope,
                "id": uuid4(),
                "row_id": row_id,
                "mapping_id": mappings[movement.source_account_name],
                "side": movement.side,
                "occurred_on": movement.occurred_on,
                "amount": movement.amount,
                "source_comment": movement.source_comment,
            }
            for movement in row.movements
        )
    await session.execute(insert(ImportRow), source_rows)
    if movements:
        await session.execute(insert(ImportMovement), movements)


async def staging_counts(
    session: AsyncSession, attempt: ImportAttempt
) -> tuple[int, int]:
    row_count, movement_count = (
        await session.execute(
            select(
                select(func.count())
                .select_from(ImportRow)
                .where(
                    ImportRow.user_id == attempt.user_id,
                    ImportRow.attempt_id == attempt.id,
                )
                .scalar_subquery(),
                select(func.count())
                .select_from(ImportMovement)
                .where(
                    ImportMovement.user_id == attempt.user_id,
                    ImportMovement.attempt_id == attempt.id,
                )
                .scalar_subquery(),
            )
        )
    ).one()
    return row_count, movement_count
