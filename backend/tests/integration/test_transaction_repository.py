"""Owner-scoped transaction reads on the migrated PostgreSQL schema."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.transactions.models import Transaction
from financeiq.modules.transactions.repository import TransactionRepository
from tests.support.financial import archive_account, book, cancel

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


async def test_reads_only_current_owners_active_transactions(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        archived = await book(connection, ("-100.01",))
        own = await book(connection, owner=archived.owner, occurred_on="2026-10-02")
        foreign = await book(connection, occurred_on="2026-10-03")
        cancelled = await book(
            connection, owner=own.owner, account=own.account, occurred_on="2026-10-04"
        )

    async with financial_engine.begin() as connection:
        await cancel(connection, cancelled)
        await archive_account(connection, archived)

    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        repository = TransactionRepository(session, user_id=own.owner)
        foreign_fact = await session.get(Transaction, foreign.facts[0])
        assert foreign_fact is not None
        assert await repository.get_transaction(foreign_fact.id) is None
        assert await repository.get_transaction(cancelled.facts[0]) is None
        assert await repository.get_transaction(uuid4()) is None

        archived_fact = await repository.get_transaction(archived.facts[0])
        assert archived_fact is not None
        assert archived_fact.account_id == archived.account
        assert archived_fact.amount == Decimal("-100.01")

        page = await repository.list_transactions()
        assert [fact.id for fact in page.items] == [own.facts[0], archived.facts[0]]
        assert page.next_position is None

        other_repository = TransactionRepository(session, user_id=foreign.owner)
        assert await other_repository.get_transaction(own.facts[0]) is None
        other_page = await other_repository.list_transactions()
        assert [fact.id for fact in other_page.items] == [foreign.facts[0]]
        assert other_page.next_position is None


async def test_pages_use_date_then_descending_uuid_and_skip_no_ties(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        earlier = await book(connection, ("-18.00",) * 3)
        later = await book(connection, owner=earlier.owner, occurred_on="2026-10-02")

    day = date(2026, 10, 1)
    positions = [
        (date(2026, 10, 2), later.facts[0]),
        *((day, fact) for fact in sorted(earlier.facts, reverse=True)),
    ]
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        repository = TransactionRepository(session, user_id=earlier.owner)
        after = None
        for index, position in enumerate(positions):
            page = await repository.list_transactions(after=after, limit=1)
            assert [(fact.occurred_on, fact.id) for fact in page.items] == [position]
            after = page.next_position
            assert after == (position if index < len(positions) - 1 else None)

        empty_page = await repository.list_transactions(after=positions[-1], limit=1)
        assert empty_page.items == []
        assert empty_page.next_position is None


async def test_default_and_maximum_page_sizes(financial_engine: AsyncEngine) -> None:
    async with financial_engine.begin() as connection:
        source = await book(connection, ("-1.00",) * 101)

    expected = sorted(source.facts, reverse=True)
    day = date(2026, 10, 1)
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        repository = TransactionRepository(session, user_id=source.owner)
        default = await repository.list_transactions()
        assert [fact.id for fact in default.items] == expected[:50]
        assert default.next_position == (day, expected[49])

        largest = await repository.list_transactions(limit=100)
        assert [fact.id for fact in largest.items] == expected[:100]
        assert largest.next_position == (day, expected[99])
        last = await repository.list_transactions(
            after=largest.next_position, limit=100
        )
        assert [fact.id for fact in last.items] == expected[100:]
        assert last.next_position is None

        for invalid in (0, 101):
            with pytest.raises(ValueError):
                await repository.list_transactions(limit=invalid)


async def test_continuation_observes_commits_after_the_first_page(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        older = await book(connection)
        anchor = await book(connection, owner=older.owner, occurred_on="2026-10-03")

    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        repository = TransactionRepository(session, user_id=older.owner)
        first = await repository.list_transactions(limit=1)
        assert [fact.id for fact in first.items] == [anchor.facts[0]]
        assert first.next_position == (date(2026, 10, 3), anchor.facts[0])

    async with financial_engine.begin() as connection:
        await cancel(connection, anchor)
        ahead = await book(connection, owner=older.owner, occurred_on="2026-10-04")
        behind = await book(connection, owner=older.owner, occurred_on="2026-10-02")

    async with sessions() as session, transaction(session):
        repository = TransactionRepository(session, user_id=older.owner)
        continued = await repository.list_transactions(after=first.next_position)
        assert [fact.id for fact in continued.items] == [
            behind.facts[0],
            older.facts[0],
        ]
        assert continued.next_position is None

        refreshed = await repository.list_transactions(limit=1)
        assert [fact.id for fact in refreshed.items] == [ahead.facts[0]]
