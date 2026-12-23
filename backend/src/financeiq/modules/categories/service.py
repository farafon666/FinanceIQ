"""Category commands and registration initialization."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from asyncpg.exceptions import UniqueViolationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import RetryableDatabaseError
from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import transaction
from financeiq.modules.categories.domain import CategoryKind, normalize_category_name
from financeiq.modules.categories.models import Category
from financeiq.modules.categories.repository import (
    CategorizationRuleRepository,
    CategoryRepository,
    NewCategory,
)


class CategoryNotFound(Exception):
    pass


class CategoryNameConflict(Exception):
    pass


class InvalidCategoryName(Exception):
    pass


_DEFAULT_CATEGORIES_V1: tuple[tuple[CategoryKind, str], ...] = (
    ("income", "Зарплата"),
    ("income", "Подработка"),
    ("income", "Проценты"),
    ("expense", "Продукты"),
    ("expense", "Кафе и рестораны"),
    ("expense", "Транспорт"),
    ("expense", "Жилье и коммунальные услуги"),
    ("expense", "Здоровье"),
    ("expense", "Покупки"),
    ("expense", "Досуг"),
)


async def create_default_categories(session: AsyncSession, user_id: UUID) -> None:
    categories: list[NewCategory] = []
    for kind, default_name in _DEFAULT_CATEGORIES_V1:
        name, name_key = normalize_category_name(default_name)
        categories.append(NewCategory(kind=kind, name=name, name_key=name_key))
    await CategoryRepository(session, user_id=user_id).create_categories(categories)


async def list_categories(session: AsyncSession, *, user_id: UUID) -> list[Category]:
    async with transaction(session):
        return await CategoryRepository(session, user_id=user_id).list_categories()


async def get_category(
    session: AsyncSession, *, user_id: UUID, category_id: UUID
) -> Category | None:
    async with transaction(session):
        return await CategoryRepository(session, user_id=user_id).get_category(
            category_id
        )


async def is_category_assignable(
    session: AsyncSession,
    *,
    user_id: UUID,
    category_id: UUID,
    kind: CategoryKind,
    for_update: bool = True,
) -> bool:
    """Check an assignment in the caller's write transaction or preview snapshot."""
    category = await CategoryRepository(session, user_id=user_id).get_category(
        category_id, for_update=for_update
    )
    if category is None:
        raise CategoryNotFound
    return category.archived_at is None and category.kind == kind


async def active_category_directions(
    session: AsyncSession, *, user_id: UUID, category_ids: set[UUID]
) -> dict[UUID, str]:
    return await CategoryRepository(
        session, user_id=user_id
    ).active_category_directions(category_ids)


def _validated_name(value: str) -> tuple[str, str]:
    try:
        return normalize_category_name(value)
    except ValueError:
        raise InvalidCategoryName from None


@asynccontextmanager
async def _write_transaction(session: AsyncSession) -> AsyncIterator[None]:
    async with transaction(session):
        try:
            yield
        except IntegrityError as error:
            # The partial unique index checks writes immediately. Translate before
            # the transaction boundary sanitizes unexpected database failures.
            original = error.orig
            cause = original.__cause__ if original is not None else None
            if (
                isinstance(cause, UniqueViolationError)
                and getattr(cause, "constraint_name", None)
                == "uq_categories_active_name"
            ):
                raise CategoryNameConflict from None
            raise


async def create_category(
    session: AsyncSession, *, user_id: UUID, kind: CategoryKind, name: str
) -> Category:
    name, name_key = _validated_name(name)
    async with _write_transaction(session):
        repository = CategoryRepository(session, user_id=user_id)
        (category,) = await repository.create_categories(
            [NewCategory(kind=kind, name=name, name_key=name_key)]
        )
        return category


async def rename_category(
    session: AsyncSession, *, user_id: UUID, category_id: UUID, name: str
) -> Category:
    name, name_key = _validated_name(name)
    async with _write_transaction(session):
        await lock_financial_owner(session, user_id)
        repository = CategoryRepository(session, user_id=user_id)
        category = await repository.get_category(category_id, for_update=True)
        if category is None:
            raise CategoryNotFound
        if (category.name, category.name_key) == (name, name_key):
            return category
        return await repository.rename_category(
            category_id, name=name, name_key=name_key
        )


async def change_category_archive(
    session: AsyncSession, *, user_id: UUID, category_id: UUID, archive: bool
) -> Category:
    async def change_once() -> Category:
        async with _write_transaction(session):
            await lock_financial_owner(session, user_id)
            repository = CategoryRepository(session, user_id=user_id)
            category = await repository.get_category(category_id, for_update=True)
            if category is None:
                raise CategoryNotFound
            if archive == (category.archived_at is not None):
                return category
            if archive:
                # The archive trigger disables these rules in the same transaction.
                rules = CategorizationRuleRepository(session, user_id=user_id)
                await rules.lock_active_category_rules(category_id)
            return await repository.set_archive_state(category_id, archive=archive)

    try:
        return await change_once()
    except RetryableDatabaseError:
        return await change_once()
