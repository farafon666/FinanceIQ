"""Read-only projection of an account's active monetary movements."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.transactions.models import Transaction


@dataclass(frozen=True)
class ActiveFact:
    id: UUID
    occurred_on: date
    amount: Decimal
    description: str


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
            fact.user_id == user_id,
            fact.account_id == account_id,
            fact.occurred_on.between(start_date, end_date),
            fact.cancelled_by_id.is_(None),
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
