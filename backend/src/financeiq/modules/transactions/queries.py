"""Read-only projection of an account's active monetary movements."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.transactions.models import Transaction


@dataclass(frozen=True)
class ActiveFact:
    id: UUID
    occurred_on: date
    amount: Decimal
    description: str


def _active_fact_scope(
    *, user_id: UUID, account_id: UUID, start_date: date, end_date: date
) -> ColumnElement[bool]:
    return and_(
        Transaction.user_id == user_id,
        Transaction.account_id == account_id,
        Transaction.occurred_on.between(start_date, end_date),
        Transaction.cancelled_by_id.is_(None),
    )


async def sum_active_fact_amount(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    start_date: date,
    end_date: date,
) -> Decimal:
    statement = select(func.sum(Transaction.amount)).where(
        _active_fact_scope(
            user_id=user_id,
            account_id=account_id,
            start_date=start_date,
            end_date=end_date,
        )
    )
    amount = await session.scalar(statement)
    return Decimal("0.00") if amount is None else amount


async def stream_active_facts(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    start_date: date,
    end_date: date,
    after: tuple[date, UUID] | None = None,
    limit: int | None = None,
) -> AsyncIterator[ActiveFact]:
    fact = Transaction
    statement = (
        select(fact.id, fact.occurred_on, fact.amount, fact.description)
        .where(
            _active_fact_scope(
                user_id=user_id,
                account_id=account_id,
                start_date=start_date,
                end_date=end_date,
            )
        )
        .order_by(fact.occurred_on.desc(), fact.id.desc())
        .limit(limit)
        .execution_options(yield_per=1000)
    )
    if after is not None:
        statement = statement.where(tuple_(fact.occurred_on, fact.id) < after)
    rows = await session.stream(statement)
    try:
        async for row in rows.tuples():
            yield ActiveFact(*row)
    finally:
        await rows.close()
