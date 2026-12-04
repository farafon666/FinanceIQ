"""Category repository behavior under the runtime role on the migrated schema."""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.auth.repository import insert_user
from financeiq.modules.categories.models import Category
from financeiq.modules.categories.repository import CategoryRepository, NewCategory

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


async def test_create_and_read_categories_by_owner(
    financial_engine: AsyncEngine, owners: tuple[UUID, UUID]
) -> None:
    first, second = owners
    sessions = create_session_factory(financial_engine)
    income = NewCategory(kind="income", name="Прочее", name_key="прочее")
    expense = NewCategory(kind="expense", name="Прочее", name_key="прочее")

    async with sessions() as session, transaction(session):
        repository = CategoryRepository(session, user_id=second)
        (foreign,) = await repository.create_categories([expense])

    async with sessions() as session, transaction(session):
        repository = CategoryRepository(session, user_id=first)
        assert await repository.list_categories() == []
        cached_foreign = await session.get(Category, foreign.id)
        assert cached_foreign is not None
        assert await repository.get_category(cached_foreign.id) is None
        assert await repository.get_category(uuid4()) is None

        created = await repository.create_categories([income, expense])
        assert [(row.kind, row.name, row.name_key) for row in created] == [
            (income.kind, income.name, income.name_key),
            (expense.kind, expense.name, expense.name_key),
        ]
        assert all(
            row.user_id == first
            and row.archived_at is None
            and row.created_at.tzinfo is not None
            for row in created
        )
        assert len({foreign.id, *(row.id for row in created)}) == 3

    income_row, expense_row = created
    async with sessions() as session, transaction(session):
        await lock_financial_owner(session, first)
        await session.execute(
            update(Category)
            .where(Category.user_id == first, Category.id == expense_row.id)
            .values(archived_at=func.clock_timestamp())
        )

    async with sessions() as session, transaction(session):
        first_repository = CategoryRepository(session, user_id=first)
        second_repository = CategoryRepository(session, user_id=second)
        assert [row.id for row in await first_repository.list_categories()] == sorted(
            (income_row.id, expense_row.id)
        )
        assert [row.id for row in await second_repository.list_categories()] == [
            foreign.id
        ]
        archived = await first_repository.get_category(expense_row.id)
        assert archived is not None and archived.archived_at is not None
        assert await second_repository.get_category(archived.id) is None


async def test_duplicate_active_name_rolls_back_the_batch(
    financial_engine: AsyncEngine, owners: tuple[UUID, UUID]
) -> None:
    owner, _ = owners
    sessions = create_session_factory(financial_engine)
    existing = NewCategory(kind="expense", name="Продукты", name_key="продукты")
    async with sessions() as session, transaction(session):
        repository = CategoryRepository(session, user_id=owner)
        (original,) = await repository.create_categories([existing])

    available = NewCategory(kind="expense", name="Кафе", name_key="кафе")
    duplicate = NewCategory(kind="expense", name="ПРОДУКТЫ", name_key="продукты")
    with pytest.raises(IntegrityError) as caught:
        async with sessions.begin() as session:
            await CategoryRepository(session, user_id=owner).create_categories(
                [available, duplicate]
            )
    assert getattr(caught.value.orig, "sqlstate", None) == "23505"

    async with sessions() as session, transaction(session):
        repository = CategoryRepository(session, user_id=owner)
        assert [row.id for row in await repository.list_categories()] == [original.id]
