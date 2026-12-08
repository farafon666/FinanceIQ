"""Read the current owner's financial transactions."""

from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.session import transaction
from financeiq.modules.transactions.repository import (
    TransactionFilters,
    TransactionPage,
    TransactionRepository,
    TransactionView,
)


async def get_transaction(
    session: AsyncSession, *, user_id: UUID, transaction_id: UUID
) -> TransactionView | None:
    async with transaction(session):
        repository = TransactionRepository(session, user_id=user_id)
        return await repository.get_transaction(transaction_id)


async def list_transactions(
    session: AsyncSession,
    *,
    user_id: UUID,
    filters: TransactionFilters,
    after: tuple[date, UUID] | None,
    limit: int,
) -> TransactionPage:
    async with transaction(session):
        repository = TransactionRepository(session, user_id=user_id)
        return await repository.list_transactions(
            filters=filters, after=after, limit=limit
        )
