"""Account repository behavior under the runtime role on the migrated schema."""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.accounts.models import Account
from financeiq.modules.accounts.repository import AccountRepository
from financeiq.modules.auth.repository import insert_user
from tests.support.financial import archive_account, book

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def owners(financial_engine: AsyncEngine) -> tuple[UUID, UUID]:
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        first = await insert_user(
            session,
            email="first@example.test",
            password_hash="synthetic",
            timezone="UTC",
        )
        second = await insert_user(
            session,
            email="second@example.test",
            password_hash="synthetic",
            timezone="UTC",
        )
        assert first is not None and second is not None
    return first, second


async def test_create_and_read_accounts_by_owner(
    financial_engine: AsyncEngine, owners: tuple[UUID, UUID]
) -> None:
    first, second = owners
    sessions = create_session_factory(financial_engine)
    name = "Основной"

    async with sessions() as session, transaction(session):
        foreign = await AccountRepository(session, user_id=second).create_account(
            name=name
        )

    async with sessions() as session, transaction(session):
        repository = AccountRepository(session, user_id=first)
        assert await repository.list_accounts() == []
        cached_foreign = await session.get(Account, foreign.id)
        assert cached_foreign is not None
        assert await repository.get_account(cached_foreign.id) is None
        assert await repository.get_account(uuid4()) is None

        created = await repository.create_account(name=name)
        assert created.id != foreign.id
        assert created.user_id == first
        assert created.currency_code == "RUB"
        assert created.created_at.tzinfo is not None
        assert created.archived_at is None
        assert created.facts_version == 0

    async with sessions() as session, transaction(session):
        first_repository = AccountRepository(session, user_id=first)
        second_repository = AccountRepository(session, user_id=second)
        assert [row.id for row in await first_repository.list_accounts()] == [
            created.id
        ]
        assert [row.id for row in await second_repository.list_accounts()] == [
            foreign.id
        ]
        own = await first_repository.get_account(created.id)
        other = await second_repository.get_account(foreign.id)
        assert own is not None and own.user_id == first and own.name == name
        assert other is not None and other.user_id == second and other.name == name
        assert await second_repository.get_account(created.id) is None


async def test_list_accounts_includes_own_archive_in_id_order(
    financial_engine: AsyncEngine, owners: tuple[UUID, UUID]
) -> None:
    first, second = owners
    async with financial_engine.begin() as connection:
        archived = await book(connection, owner=first, accept=False)
        foreign_archive = await book(connection, owner=second, accept=False)
        await archive_account(connection, archived)
        await archive_account(connection, foreign_archive)

    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        repository = AccountRepository(session, user_id=first)
        active = await repository.create_account(name="Карта")
        accounts = await repository.list_accounts()
        assert [row.id for row in accounts] == sorted((active.id, archived.account))
        historical = await repository.get_account(archived.account)
        assert historical is not None and historical.archived_at is not None
        assert await repository.get_account(foreign_archive.account) is None


async def test_create_account_rolls_back_with_the_callers_transaction(
    financial_engine: AsyncEngine, owners: tuple[UUID, UUID]
) -> None:
    owner, _ = owners
    sessions = create_session_factory(financial_engine)
    async with sessions() as session:
        await session.begin()
        account = await AccountRepository(session, user_id=owner).create_account(
            name="Наличные"
        )
        account_id = account.id
        await session.rollback()

    async with sessions() as session, transaction(session):
        repository = AccountRepository(session, user_id=owner)
        assert await repository.get_account(account_id) is None
        assert await repository.list_accounts() == []
