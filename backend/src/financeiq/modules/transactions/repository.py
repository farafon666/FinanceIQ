"""Store and read transactions for a verified owner in the caller's transaction."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Select, and_, case, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from financeiq.db.financial_actions import FinancialActionTransaction
from financeiq.modules.transactions.contracts import NewImportedFact
from financeiq.modules.transactions.models import Transaction
from financeiq.shared.financial_evidence import TransactionKind, TransactionState

_original = aliased(Transaction, name="refund_original")
_effective_category_id = case(
    (Transaction.refund_of_transaction_id.is_not(None), _original.category_id),
    else_=Transaction.category_id,
)


@dataclass(frozen=True)
class TransactionView:
    id: UUID
    account_id: UUID
    occurred_on: date
    amount: Decimal
    description: str
    kind: str
    category_id: UUID | None


@dataclass(frozen=True)
class TransactionFilters:
    start_date: date | None = None
    end_date: date | None = None
    account_id: UUID | None = None
    category_id: UUID | None = None
    kind: TransactionKind | None = None


_NO_FILTERS = TransactionFilters()


@dataclass(frozen=True)
class TransactionPage:
    items: list[TransactionView]
    next_position: tuple[date, UUID] | None


class TransactionRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def insert_imported_facts(
        self, *, action_id: UUID, facts: Sequence[NewImportedFact]
    ) -> None:
        records = [
            Transaction(
                id=fact.id,
                user_id=self._user_id,
                account_id=fact.account_id,
                source_movement_id=fact.source_movement_id,
                occurred_on=fact.occurred_on,
                amount=fact.amount,
                description=fact.description,
                kind=fact.kind,
                last_action_id=action_id,
            )
            for fact in facts
        ]
        self._session.add_all(records)
        await self._session.flush()
        self._session.add_all(
            FinancialActionTransaction(
                user_id=self._user_id,
                action_id=action_id,
                transaction_id=record.id,
                before_state={},
                after_state=TransactionState.model_validate(
                    record, from_attributes=True
                ).model_dump(mode="json"),
            )
            for record in records
        )
        await self._session.flush()

    def _active_transactions(
        self,
    ) -> Select[tuple[UUID, UUID, date, Decimal, str, str, UUID | None]]:
        return (
            select(
                Transaction.id,
                Transaction.account_id,
                Transaction.occurred_on,
                Transaction.amount,
                Transaction.description,
                Transaction.kind,
                _effective_category_id,
            )
            .outerjoin(
                _original,
                and_(
                    _original.user_id == Transaction.user_id,
                    _original.id == Transaction.refund_of_transaction_id,
                ),
            )
            .where(
                Transaction.user_id == self._user_id,
                Transaction.cancelled_by_id.is_(None),
            )
        )

    async def get_transaction(self, transaction_id: UUID) -> TransactionView | None:
        statement = self._active_transactions().where(Transaction.id == transaction_id)
        row = (await self._session.execute(statement)).tuples().one_or_none()
        return None if row is None else TransactionView(*row)

    async def list_transactions(
        self,
        *,
        filters: TransactionFilters = _NO_FILTERS,
        after: tuple[date, UUID] | None = None,
        limit: int = 50,
    ) -> TransactionPage:
        if not 1 <= limit <= 100:
            raise ValueError("Transaction page size must be from 1 to 100.")

        statement = (
            self._active_transactions()
            .order_by(Transaction.occurred_on.desc(), Transaction.id.desc())
            .limit(limit + 1)
        )
        if filters.start_date is not None:
            statement = statement.where(Transaction.occurred_on >= filters.start_date)
        if filters.end_date is not None:
            statement = statement.where(Transaction.occurred_on < filters.end_date)
        if filters.account_id is not None:
            statement = statement.where(Transaction.account_id == filters.account_id)
        if filters.category_id is not None:
            statement = statement.where(_effective_category_id == filters.category_id)
        if filters.kind is not None:
            statement = statement.where(Transaction.kind == filters.kind)
        if after is not None:
            statement = statement.where(
                tuple_(Transaction.occurred_on, Transaction.id) < after
            )

        rows = (await self._session.execute(statement)).tuples()
        items = [TransactionView(*row) for row in rows]
        if len(items) <= limit:
            return TransactionPage(items=items, next_position=None)

        items.pop()
        last = items[-1]
        return TransactionPage(items=items, next_position=(last.occurred_on, last.id))
