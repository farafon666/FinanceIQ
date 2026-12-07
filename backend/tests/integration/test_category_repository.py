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
from financeiq.modules.categories.domain import RuleMatch, find_first_match
from financeiq.modules.categories.models import Category
from financeiq.modules.categories.repository import (
    CategorizationRuleRepository,
    CategoryRepository,
    NewCategory,
)
from financeiq.modules.categories.rule_service import (
    change_priorities,
    load_matching_rules,
)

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


async def test_matching_reads_eligible_owner_rules_in_current_priority_order(
    financial_engine: AsyncEngine, owners: tuple[UUID, UUID]
) -> None:
    owner, other_owner = owners
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        (foreign_category,) = await CategoryRepository(
            session, user_id=other_owner
        ).create_categories([NewCategory("expense", "Foreign", "foreign")])
        foreign_rule = await CategorizationRuleRepository(
            session, user_id=other_owner
        ).create_rule(
            category_id=foreign_category.id, pattern="кафе", priority=1, is_active=True
        )

    async with sessions() as session, transaction(session):
        archive, income, expense, other_expense = await CategoryRepository(
            session, user_id=owner
        ).create_categories(
            [
                NewCategory("expense", "Archive", "archive"),
                NewCategory("income", "Income", "income"),
                NewCategory("expense", "Expense", "expense"),
                NewCategory("expense", "Other", "other"),
            ]
        )
        rules = CategorizationRuleRepository(session, user_id=owner)
        await rules.create_rule(
            category_id=archive.id, pattern="кафе", priority=1, is_active=True
        )
        await rules.create_rule(
            category_id=expense.id, pattern="кафе", priority=2, is_active=False
        )
        await rules.create_rule(
            category_id=expense.id, pattern="\t\u00a0", priority=3, is_active=True
        )
        income_rule = await rules.create_rule(
            category_id=income.id, pattern="кафе", priority=4, is_active=True
        )
        longer_rule = await rules.create_rule(
            category_id=other_expense.id,
            pattern="кафе у дома",
            priority=20,
            is_active=True,
        )
        shorter_rule = await rules.create_rule(
            category_id=expense.id, pattern="  КАФЕ  ", priority=10, is_active=True
        )

    async with sessions() as session, transaction(session):
        await lock_financial_owner(session, owner)
        await session.execute(
            update(Category)
            .where(Category.user_id == owner, Category.id == archive.id)
            .values(archived_at=func.clock_timestamp())
        )

    description = "\tКафе\u00a0у\nдома "
    shorter_match = RuleMatch(category_id=expense.id, rule_id=shorter_rule.id)
    longer_match = RuleMatch(category_id=other_expense.id, rule_id=longer_rule.id)
    income_match = RuleMatch(category_id=income.id, rule_id=income_rule.id)
    async with sessions() as session, transaction(session, read_only_snapshot=True):
        initial_rules = await load_matching_rules(session, user_id=owner)
        foreign_rules = await load_matching_rules(session, user_id=other_owner)
        assert [rule.match for rule in initial_rules] == [
            income_match,
            shorter_match,
            longer_match,
        ]
        assert find_first_match(
            initial_rules, kind="expense", description=description
        ) == (shorter_match)
        assert find_first_match(
            initial_rules, kind="income", description=description
        ) == (income_match)
        assert (
            find_first_match(initial_rules, kind="expense", description="Прочее")
            is None
        )
        assert find_first_match(
            foreign_rules, kind="expense", description=description
        ) == (RuleMatch(category_id=foreign_category.id, rule_id=foreign_rule.id))

    async with sessions() as session:
        await change_priorities(
            session, user_id=owner, priorities={shorter_rule.id: 20, longer_rule.id: 10}
        )
        async with transaction(session, read_only_snapshot=True):
            current_rules = await load_matching_rules(session, user_id=owner)

    assert find_first_match(current_rules, kind="expense", description=description) == (
        longer_match
    )
    assert find_first_match(initial_rules, kind="expense", description=description) == (
        shorter_match
    )
