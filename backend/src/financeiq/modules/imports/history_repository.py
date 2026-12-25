"""Owner-scoped reads of import history and immutable action results."""

from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from financeiq.db.financial_actions import FinancialAction
from financeiq.modules.imports.models import (
    ImportAttempt,
    ImportBatch,
    ImportCancellation,
)

type AttemptRow = tuple[ImportAttempt, bool, datetime | None, UUID | None]


class CancellationRow(NamedTuple):
    batch_id: UUID
    cancellation_id: UUID
    cancelled_at: datetime
    reason: str | None
    result: dict[str, JsonValue]
    plan_version: int
    plan_digest: bytes


def _attempts(user_id: UUID) -> Select[tuple[ImportAttempt, bool, datetime, UUID]]:
    attempt = ImportAttempt
    return (
        select(
            attempt,
            attempt.expires_at <= func.statement_timestamp(),
            FinancialAction.created_at,
            ImportCancellation.id,
        )
        .outerjoin(
            FinancialAction,
            and_(
                FinancialAction.user_id == user_id,
                FinancialAction.id == attempt.accepted_action_id,
                FinancialAction.source_attempt_id == attempt.id,
                FinancialAction.action_type == "import_confirm",
            ),
        )
        .outerjoin(
            ImportCancellation,
            and_(
                ImportCancellation.user_id == user_id,
                ImportCancellation.attempt_id == attempt.id,
            ),
        )
        .where(attempt.user_id == user_id)
        .options(
            load_only(
                attempt.id,
                attempt.batch_id,
                attempt.attempt_number,
                attempt.status,
                attempt.received_at,
                attempt.expires_at,
                attempt.source_row_count,
                attempt.movement_count,
                attempt.error_code,
                raiseload=True,
            )
        )
    )


async def list_batches(
    session: AsyncSession,
    user_id: UUID,
    *,
    after: tuple[datetime, UUID] | None,
    limit: int,
) -> list[ImportBatch]:
    batch = ImportBatch
    statement = (
        select(batch)
        .where(batch.user_id == user_id)
        .options(
            load_only(
                batch.id,
                batch.created_at,
                batch.source_code,
                batch.format_code,
                batch.byte_size,
                raiseload=True,
            )
        )
    )
    if after is not None:
        created_at, identity = after
        statement = statement.where(
            or_(
                batch.created_at < created_at,
                and_(batch.created_at == created_at, batch.id > identity),
            )
        )
    statement = statement.order_by(batch.created_at.desc(), batch.id).limit(limit)
    return list(await session.scalars(statement))


async def latest_attempts(
    session: AsyncSession, user_id: UUID, batch_ids: list[UUID]
) -> dict[UUID, AttemptRow]:
    if not batch_ids:
        return {}
    attempt = ImportAttempt
    batch = ImportBatch
    latest = (
        select(attempt.id)
        .where(attempt.user_id == user_id, attempt.batch_id == batch.id)
        .order_by(attempt.attempt_number.desc())
        .limit(1)
        .correlate(batch)
        .scalar_subquery()
    )
    identities = select(latest).where(batch.user_id == user_id, batch.id.in_(batch_ids))
    rows = await session.execute(_attempts(user_id).where(attempt.id.in_(identities)))
    return {row[0].batch_id: row for row in rows.tuples()}


async def batch_exists(session: AsyncSession, user_id: UUID, batch_id: UUID) -> bool:
    statement = select(ImportBatch.id).where(
        ImportBatch.user_id == user_id, ImportBatch.id == batch_id
    )
    return await session.scalar(statement) is not None


async def list_attempts(
    session: AsyncSession,
    user_id: UUID,
    batch_id: UUID,
    *,
    after: int | None,
    limit: int,
) -> list[AttemptRow]:
    attempt = ImportAttempt
    statement = _attempts(user_id).where(attempt.batch_id == batch_id)
    if after is not None:
        statement = statement.where(attempt.attempt_number < after)
    statement = statement.order_by(attempt.attempt_number.desc()).limit(limit)
    return list((await session.execute(statement)).tuples())


async def read_attempt(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> (
    tuple[
        ImportAttempt, bool, datetime | None, UUID | None, dict[str, JsonValue] | None
    ]
    | None
):
    statement = (
        _attempts(user_id)
        .where(ImportAttempt.id == attempt_id)
        .add_columns(FinancialAction.details["result"])
    )
    return (await session.execute(statement)).tuples().one_or_none()


async def read_cancellation(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> CancellationRow | None:
    cancellation = ImportCancellation
    statement = (
        select(
            ImportAttempt.batch_id,
            cancellation.id,
            FinancialAction.created_at,
            FinancialAction.reason,
            FinancialAction.details["result"],
            FinancialAction.plan_version,
            FinancialAction.plan_digest,
        )
        .select_from(cancellation)
        .join(
            ImportAttempt,
            and_(
                ImportAttempt.user_id == user_id,
                ImportAttempt.id == cancellation.attempt_id,
            ),
        )
        .join(
            FinancialAction,
            and_(
                FinancialAction.user_id == user_id,
                FinancialAction.id == cancellation.action_id,
                FinancialAction.source_attempt_id == cancellation.attempt_id,
                FinancialAction.action_type == "import_cancel",
            ),
        )
        .where(cancellation.user_id == user_id, cancellation.attempt_id == attempt_id)
    )
    row = (await session.execute(statement)).tuples().one_or_none()
    return None if row is None else CancellationRow(*row)
