"""Read and manage one owner's categorization rules."""

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import RetryableDatabaseError
from financeiq.db.locks import lock_financial_owner, lock_financial_rows
from financeiq.db.session import transaction
from financeiq.modules.categories.domain import (
    MatchingRule,
    RuleMatch,
    category_text_v1,
    normalize_rule_pattern,
)
from financeiq.modules.categories.models import CategorizationRule, Category
from financeiq.modules.categories.repository import (
    CategorizationRuleRepository,
    CategoryRepository,
)


class RuleResourceNotFound(Exception):
    pass


class InvalidRulePattern(Exception):
    pass


class RulePriorityConflict(Exception):
    pass


class RuleCategoryArchived(Exception):
    pass


def _validated_pattern(pattern: str) -> str:
    try:
        return normalize_rule_pattern(pattern)
    except ValueError:
        raise InvalidRulePattern from None


async def _write_rules[Result](
    session: AsyncSession,
    user_id: UUID,
    command: Callable[[], Awaitable[Result]],
) -> Result:
    async def write_once() -> Result:
        async with transaction(session):
            await lock_financial_owner(session, user_id)
            return await command()

    try:
        return await write_once()
    except RetryableDatabaseError:
        return await write_once()


async def _lock_category(
    session: AsyncSession, user_id: UUID, category_id: UUID
) -> Category:
    category = await CategoryRepository(session, user_id=user_id).get_category(
        category_id, for_update=True
    )
    if category is None:
        raise RuleResourceNotFound
    return category


async def _check_active_rule(
    repository: CategorizationRuleRepository,
    category: Category,
    priority: int,
    *,
    rule_id: UUID | None = None,
) -> None:
    if category.archived_at is not None:
        raise RuleCategoryArchived
    if await repository.active_priority_in_use(priority, excluding_rule_id=rule_id):
        raise RulePriorityConflict


async def get_rule(
    session: AsyncSession, *, user_id: UUID, rule_id: UUID
) -> CategorizationRule:
    async with transaction(session):
        rule = await CategorizationRuleRepository(session, user_id=user_id).get_rule(
            rule_id
        )
        if rule is None:
            raise RuleResourceNotFound
        return rule


async def list_rules(
    session: AsyncSession, *, user_id: UUID
) -> list[CategorizationRule]:
    async with transaction(session):
        return await CategorizationRuleRepository(session, user_id=user_id).list_rules()


async def load_matching_rules(
    session: AsyncSession, *, user_id: UUID
) -> tuple[MatchingRule, ...]:
    """Prepare one owner's rule set within the caller's transaction."""
    rows = await CategorizationRuleRepository(
        session, user_id=user_id
    ).list_rules_for_matching()
    rules: list[MatchingRule] = []
    for rule_id, category_id, kind, pattern in rows:
        pattern_key = category_text_v1(pattern)
        if pattern_key:  # Older direct SQL can leave a whitespace-only pattern.
            rules.append(
                MatchingRule(
                    kind=kind,
                    pattern_key=pattern_key,
                    match=RuleMatch(category_id=category_id, rule_id=rule_id),
                )
            )
    return tuple(rules)


async def change_priorities(
    session: AsyncSession, *, user_id: UUID, priorities: dict[UUID, int]
) -> list[CategorizationRule]:
    async def reorder() -> list[CategorizationRule]:
        repository = CategorizationRuleRepository(session, user_id=user_id)
        rules = await repository.list_rules()
        rules_by_id = {rule.id: rule for rule in rules}
        if priorities.keys() - rules_by_id.keys():
            raise RuleResourceNotFound

        active_priorities = [
            priorities.get(rule.id, rule.priority) for rule in rules if rule.is_active
        ]
        if len(set(active_priorities)) != len(active_priorities):
            raise RulePriorityConflict

        changes = {
            rule_id: priority
            for rule_id, priority in priorities.items()
            if rules_by_id[rule_id].priority != priority
        }
        if not changes:
            return rules
        await lock_financial_rows(session, user_id, rule_ids=changes.keys())
        await repository.update_priorities(changes)
        return await repository.list_rules()

    return await _write_rules(session, user_id, reorder)


async def create_rule(
    session: AsyncSession,
    *,
    user_id: UUID,
    category_id: UUID,
    pattern: str,
    priority: int,
    is_active: bool,
) -> CategorizationRule:
    display_pattern = _validated_pattern(pattern)

    async def create() -> CategorizationRule:
        repository = CategorizationRuleRepository(session, user_id=user_id)
        category = await _lock_category(session, user_id, category_id)
        if is_active:
            await _check_active_rule(repository, category, priority)
        return await repository.create_rule(
            category_id=category_id,
            pattern=display_pattern,
            priority=priority,
            is_active=is_active,
        )

    return await _write_rules(session, user_id, create)


async def edit_rule(
    session: AsyncSession,
    *,
    user_id: UUID,
    rule_id: UUID,
    category_id: UUID | None = None,
    pattern: str | None = None,
    is_active: bool | None = None,
) -> CategorizationRule:
    display_pattern = _validated_pattern(pattern) if pattern is not None else None

    async def edit() -> CategorizationRule:
        repository = CategorizationRuleRepository(session, user_id=user_id)
        rule = await repository.get_rule(rule_id)
        if rule is None:
            raise RuleResourceNotFound
        target = await _lock_category(session, user_id, category_id or rule.category_id)
        await lock_financial_rows(session, user_id, rule_ids=(rule_id,))

        updated_pattern = rule.pattern if display_pattern is None else display_pattern
        updated_active = rule.is_active if is_active is None else is_active
        if updated_active:
            if not rule.is_active and display_pattern is None:
                # Direct SQL predates this API and can store a whitespace-only pattern.
                _validated_pattern(rule.pattern)
            await _check_active_rule(repository, target, rule.priority, rule_id=rule_id)
        if (target.id, updated_pattern, updated_active) == (
            rule.category_id,
            rule.pattern,
            rule.is_active,
        ):
            return rule
        return await repository.update_rule(
            rule_id,
            category_id=target.id,
            pattern=updated_pattern,
            is_active=updated_active,
        )

    return await _write_rules(session, user_id, edit)
