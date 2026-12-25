"""Read the immutable provenance for cancellation of an accepted attempt."""

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import NotNullable, Uuid, any_, insert, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.imports.models import (
    ImportAttempt,
    ImportCancellation,
    ImportMovement,
)


async def accepted_movements(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> list[tuple[str, UUID, UUID, date, Decimal]]:
    movement = ImportMovement
    statement = (
        select(
            movement.decision,
            NotNullable(movement.result_transaction_id),
            NotNullable(movement.account_id),
            NotNullable(movement.occurred_on),
            NotNullable(movement.amount),
        )
        .where(movement.user_id == user_id, movement.attempt_id == attempt_id)
        .order_by(movement.result_transaction_id)
    )
    # C-06 ensures accepted movements have these fields and are insert or link.
    return list((await session.execute(statement)).tuples())


async def external_observations(
    session: AsyncSession, user_id: UUID, attempt_id: UUID, excluded_ids: set[UUID]
) -> list[tuple[UUID, UUID, UUID]]:
    if not excluded_ids:
        return []
    movement = ImportMovement
    other = ImportAttempt
    cancelled = select(ImportCancellation.id).where(
        ImportCancellation.user_id == user_id, ImportCancellation.attempt_id == other.id
    )
    statement = (
        select(other.batch_id, other.id, NotNullable(movement.result_transaction_id))
        .select_from(movement)
        .join(
            other,
            (other.user_id == movement.user_id) & (other.id == movement.attempt_id),
        )
        .where(
            movement.user_id == user_id,
            movement.decision == "link",
            movement.result_transaction_id
            == any_(literal(sorted(excluded_ids), ARRAY(Uuid))),
            other.id != attempt_id,
            other.status == "accepted",
            ~cancelled.exists(),
        )
        .order_by(other.batch_id, other.id, movement.result_transaction_id)
    )
    return list((await session.execute(statement)).tuples())


async def record_cancellation(
    session: AsyncSession,
    *,
    user_id: UUID,
    attempt_id: UUID,
    action_id: UUID,
    cancellation_id: UUID,
) -> None:
    await session.execute(
        insert(ImportCancellation).values(
            id=cancellation_id,
            user_id=user_id,
            attempt_id=attempt_id,
            action_id=action_id,
        )
    )
