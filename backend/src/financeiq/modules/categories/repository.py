"""Category and rule persistence in the caller's transaction."""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import ColumnElement, DateTime, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner
from financeiq.modules.categories.domain import CategoryKind
from financeiq.modules.categories.models import CategorizationRule, Category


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

    async def active_category_directions(
        self, category_ids: set[UUID]
    ) -> dict[UUID, str]:
        if not category_ids:
            return {}
        statement = select(Category.id, Category.kind).where(
            Category.user_id == self._user_id,
            Category.id.in_(category_ids),
            Category.archived_at.is_(None),
        )
        return {
            identity: kind
            for identity, kind in (await self._session.execute(statement)).tuples()
        }

    def _category_scope(self, category_id: UUID) -> ColumnElement[bool]:
        return (Category.user_id == self._user_id) & (Category.id == category_id)

    async def get_category(
        self, category_id: UUID, *, for_update: bool = False
    ) -> Category | None:
        statement = select(Category).where(self._category_scope(category_id))
        if for_update:
            statement = statement.with_for_update(key_share=True).execution_options(
                populate_existing=True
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

    async def rename_category(
        self, category_id: UUID, *, name: str, name_key: str
    ) -> Category:
        statement = (
            update(Category)
            .where(self._category_scope(category_id))
            .values(name=name, name_key=name_key)
            .returning(Category)
        )
        return (await self._session.scalars(statement)).one()

    async def set_archive_state(self, category_id: UUID, *, archive: bool) -> Category:
        archived_at = (
            func.greatest(
                func.clock_timestamp(),
                Category.created_at,
                type_=DateTime(timezone=True),
            )
            if archive
            else None
        )
        statement = (
            update(Category)
            .where(self._category_scope(category_id))
            .values(archived_at=archived_at)
            .returning(Category)
            .execution_options(populate_existing=True)
        )
        return (await self._session.scalars(statement)).one()


class CategorizationRuleRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def list_rules(self) -> list[CategorizationRule]:
        statement = (
            select(CategorizationRule)
            .where(CategorizationRule.user_id == self._user_id)
            .order_by(CategorizationRule.priority, CategorizationRule.id)
            .execution_options(populate_existing=True)
        )
        return list(await self._session.scalars(statement))

    async def list_rules_for_matching(self) -> list[tuple[UUID, UUID, str, str]]:
        statement = (
            select(
                CategorizationRule.id,
                CategorizationRule.category_id,
                Category.kind,
                CategorizationRule.pattern,
            )
            .join(
                Category,
                (Category.id == CategorizationRule.category_id)
                & (Category.user_id == CategorizationRule.user_id),
            )
            .where(
                CategorizationRule.user_id == self._user_id,
                CategorizationRule.is_active.is_(True),
                Category.archived_at.is_(None),
            )
            .order_by(CategorizationRule.priority)
        )
        return list((await self._session.execute(statement)).tuples())

    async def lock_active_category_rules(self, category_id: UUID) -> None:
        await self._session.execute(
            select(CategorizationRule.id)
            .where(
                CategorizationRule.user_id == self._user_id,
                CategorizationRule.category_id == category_id,
                CategorizationRule.is_active.is_(True),
            )
            .order_by(CategorizationRule.id)
            .with_for_update(key_share=True)
        )

    def _rule_scope(self, rule_id: UUID) -> ColumnElement[bool]:
        return (CategorizationRule.user_id == self._user_id) & (
            CategorizationRule.id == rule_id
        )

    async def get_rule(self, rule_id: UUID) -> CategorizationRule | None:
        statement = (
            select(CategorizationRule)
            .where(self._rule_scope(rule_id))
            .execution_options(populate_existing=True)
        )
        return (await self._session.scalars(statement)).one_or_none()

    async def active_priority_in_use(
        self, priority: int, *, excluding_rule_id: UUID | None = None
    ) -> bool:
        statement = select(CategorizationRule.id).where(
            CategorizationRule.user_id == self._user_id,
            CategorizationRule.active_priority == priority,
        )
        if excluding_rule_id is not None:
            statement = statement.where(CategorizationRule.id != excluding_rule_id)
        return await self._session.scalar(statement) is not None

    async def create_rule(
        self, *, category_id: UUID, pattern: str, priority: int, is_active: bool
    ) -> CategorizationRule:
        rule = CategorizationRule(
            user_id=self._user_id,
            category_id=category_id,
            pattern=pattern,
            priority=priority,
            is_active=is_active,
        )
        self._session.add(rule)
        await self._session.flush()
        return rule

    async def update_rule(
        self, rule_id: UUID, *, category_id: UUID, pattern: str, is_active: bool
    ) -> CategorizationRule:
        statement = (
            update(CategorizationRule)
            .where(self._rule_scope(rule_id))
            .values(category_id=category_id, pattern=pattern, is_active=is_active)
            .returning(CategorizationRule)
            .execution_options(populate_existing=True)
        )
        return (await self._session.scalars(statement)).one()

    async def update_priorities(self, priorities: dict[UUID, int]) -> None:
        for rule_id, priority in sorted(priorities.items()):
            await self._session.execute(
                update(CategorizationRule)
                .where(self._rule_scope(rule_id))
                .values(priority=priority)
            )
