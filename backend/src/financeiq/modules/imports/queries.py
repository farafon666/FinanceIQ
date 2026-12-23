"""Read normalized import movements for financial commands."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from financeiq.modules.imports.models import ImportAttempt, ImportMovement


@dataclass(frozen=True)
class ImportInsert:
    transaction_id: UUID | None
    account_id: UUID | None
    occurred_on: date | None
    amount: Decimal | None
    source_comment: str | None
    mixed_transfer_debit: bool


def _mixed_transfer_sides(
    incoming: type[ImportMovement],
) -> ColumnElement[bool]:
    """Find the incoming movement of the same source row, whatever its decision."""
    outgoing = ImportMovement
    return and_(
        outgoing.side == "outgoing",
        incoming.side == "incoming",
        incoming.user_id == outgoing.user_id,
        incoming.attempt_id == outgoing.attempt_id,
        incoming.row_id == outgoing.row_id,
        outgoing.amount != -incoming.amount,
    )


async def get_import_inserts(
    session: AsyncSession,
    *,
    user_id: UUID,
    attempt_id: UUID,
    movement_ids: Collection[UUID],
) -> dict[UUID, ImportInsert]:
    status = await session.scalar(
        select(ImportAttempt.status).where(
            ImportAttempt.user_id == user_id, ImportAttempt.id == attempt_id
        )
    )
    if status != "preview":
        return {}
    movement = ImportMovement
    statement = select(
        movement.id,
        movement.result_transaction_id,
        movement.account_id,
        movement.occurred_on,
        movement.amount,
        movement.source_comment,
        movement.row_id,
        movement.side,
        movement.decision,
    ).where(movement.user_id == user_id, movement.attempt_id == attempt_id)
    rows = (await session.execute(statement)).tuples().all()
    incoming = {
        row_id: amount
        for _, _, _, _, amount, _, row_id, side, _ in rows
        if side == "incoming"
    }
    selected = set(movement_ids)
    inserts: dict[UUID, ImportInsert] = {}
    for (
        identity,
        result_id,
        account_id,
        day,
        amount,
        comment,
        row_id,
        side,
        decision,
    ) in rows:
        if identity not in selected or decision != "insert":
            continue
        credit = incoming.get(row_id)
        mixed = (
            side == "outgoing"
            and amount is not None
            and credit is not None
            and amount != -credit
        )
        inserts[identity] = ImportInsert(
            result_id, account_id, day, amount, comment, mixed
        )
    return inserts


async def is_mixed_transfer_debit(
    session: AsyncSession, *, user_id: UUID, source_movement_id: UUID
) -> bool:
    """Check the originating transfer row without matching unrelated movements."""
    return source_movement_id in await mixed_transfer_debits(
        session, user_id=user_id, movement_ids=(source_movement_id,)
    )


async def mixed_transfer_debits(
    session: AsyncSession, *, user_id: UUID, movement_ids: Collection[UUID]
) -> set[UUID]:
    if not movement_ids:
        return set()
    incoming = aliased(ImportMovement)
    statement = (
        select(ImportMovement.id)
        .join(incoming, _mixed_transfer_sides(incoming))
        .where(ImportMovement.user_id == user_id, ImportMovement.id.in_(movement_ids))
    )
    return set(await session.scalars(statement))
