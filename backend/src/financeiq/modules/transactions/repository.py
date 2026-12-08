"""Read active transactions for a verified owner in the caller's transaction."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import Select, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.transactions.models import Transaction


@dataclass(frozen=True)
class TransactionPage:
    items: list[Transaction]
    next_position: tuple[date, UUID] | None


class TransactionRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    def _active_transactions(self) -> Select[tuple[Transaction]]:
        return select(Transaction).where(
            Transaction.user_id == self._user_id,
            Transaction.cancelled_by_id.is_(None),
        )

    async def get_transaction(self, transaction_id: UUID) -> Transaction | None:
        statement = self._active_transactions().where(Transaction.id == transaction_id)
        return (await self._session.scalars(statement)).one_or_none()

    async def list_transactions(
        self, *, after: tuple[date, UUID] | None = None, limit: int = 50
    ) -> TransactionPage:
        if not 1 <= limit <= 100:
            raise ValueError("Transaction page size must be from 1 to 100.")

        statement = (
            self._active_transactions()
            .order_by(Transaction.occurred_on.desc(), Transaction.id.desc())
            .limit(limit + 1)
        )
        if after is not None:
            statement = statement.where(
                tuple_(Transaction.occurred_on, Transaction.id) < after
            )

        items = list(await self._session.scalars(statement))
        if len(items) <= limit:
            return TransactionPage(items=items, next_position=None)

        items.pop()
        last = items[-1]
        return TransactionPage(items=items, next_position=(last.occurred_on, last.id))
