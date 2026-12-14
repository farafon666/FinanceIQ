"""Read normalized import movements for financial commands."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import Exists

from financeiq.modules.imports.models import ImportAttempt, ImportMovement


@dataclass(frozen=True)
class ImportInsert:
    transaction_id: UUID | None
    account_id: UUID | None
    occurred_on: date | None
    amount: Decimal | None
    source_comment: str | None
    mixed_transfer_debit: bool


def _mixed_transfer_debit_exists() -> Exists:
    """Find the incoming movement of the same source row, whatever its decision."""
    outgoing = ImportMovement
    incoming = aliased(ImportMovement)
    return (
        select(incoming.id)
        .where(
            outgoing.side == "outgoing",
            incoming.side == "incoming",
            incoming.user_id == outgoing.user_id,
            incoming.attempt_id == outgoing.attempt_id,
            incoming.row_id == outgoing.row_id,
            outgoing.amount != -incoming.amount,
        )
        .correlate(outgoing)
        .exists()
    )


async def get_import_inserts(
    session: AsyncSession,
    *,
    user_id: UUID,
    attempt_id: UUID,
    movement_ids: Collection[UUID],
) -> dict[UUID, ImportInsert]:
    movement = ImportMovement
    attempt = ImportAttempt
    statement = (
        select(
            movement.id,
            movement.result_transaction_id,
            movement.account_id,
            movement.occurred_on,
            movement.amount,
            movement.source_comment,
            _mixed_transfer_debit_exists(),
        )
        .join(
            attempt,
            and_(
                attempt.user_id == movement.user_id, attempt.id == movement.attempt_id
            ),
        )
        .where(
            movement.user_id == user_id,
            movement.attempt_id == attempt_id,
            movement.id.in_(movement_ids),
            movement.decision == "insert",
            attempt.status == "preview",
        )
    )
    rows = (await session.execute(statement)).tuples()
    return {
        movement_id: ImportInsert(result_id, account_id, day, amount, comment, mixed)
        for movement_id, result_id, account_id, day, amount, comment, mixed in rows
    }


async def is_mixed_transfer_debit(
    session: AsyncSession, *, user_id: UUID, source_movement_id: UUID
) -> bool:
    """Check the originating transfer row without matching unrelated movements."""
    statement = (
        select(_mixed_transfer_debit_exists())
        .select_from(ImportMovement)
        .where(
            ImportMovement.user_id == user_id,
            ImportMovement.id == source_movement_id,
        )
    )
    return bool(await session.scalar(statement))
