"""Category persistence for one verified owner in the caller's transaction."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner
from financeiq.modules.categories.models import Category

type CategoryKind = Literal["income", "expense"]


@dataclass(frozen=True, slots=True)
class NewCategory:
    kind: CategoryKind
    name: str
    name_key: str


class CategoryRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def list_categories(self) -> list[Category]:
        statement = (
            select(Category)
            .where(Category.user_id == self._user_id)
            .order_by(Category.id)
        )
        return list(await self._session.scalars(statement))

    async def get_category(self, category_id: UUID) -> Category | None:
        statement = select(Category).where(
            Category.user_id == self._user_id, Category.id == category_id
        )
        return (await self._session.scalars(statement)).one_or_none()

    async def create_categories(
        self, categories: Sequence[NewCategory]
    ) -> list[Category]:
        if not categories:
            return []

        await lock_financial_owner(self._session, self._user_id)
        rows = [
            Category(
                user_id=self._user_id,
                kind=category.kind,
                name=category.name,
                name_key=category.name_key,
            )
            for category in categories
        ]
        self._session.add_all(rows)
        await self._session.flush()
        return rows
