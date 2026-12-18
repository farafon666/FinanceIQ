"""Validate the owner's explicit account choices for a whole import."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.accounts.queries import active_rub_account_ids


@dataclass(frozen=True, slots=True)
class AccountMappingSelection:
    source_account_name: str
    account_id: UUID


class AccountMappingProblem(StrEnum):
    REQUIRED = "mapping_required"
    DUPLICATE = "duplicate_source_account"
    UNKNOWN_SOURCE = "unknown_source_account"
    UNAVAILABLE = "account_unavailable"


@dataclass(frozen=True, slots=True)
class AccountMappingIssue:
    source_account_name: str
    reason: AccountMappingProblem


class InvalidAccountMappings(ValueError):
    def __init__(self, issues: Collection[AccountMappingIssue]) -> None:
        super().__init__("Choose an available account for each source account.")
        self.issues = tuple(issues)


async def validate_account_mappings(
    session: AsyncSession,
    *,
    user_id: UUID,
    required_source_names: Collection[str],
    selections: Sequence[AccountMappingSelection],
) -> dict[str, UUID]:
    """Use names from the complete parsed book in the caller's transaction."""
    required = set(required_source_names)
    chosen: dict[str, UUID] = {}
    issues: list[AccountMappingIssue] = []
    for selection in selections:
        name = selection.source_account_name
        if name in chosen:
            issues.append(AccountMappingIssue(name, AccountMappingProblem.DUPLICATE))
        else:
            chosen[name] = selection.account_id

    issues.extend(
        AccountMappingIssue(name, AccountMappingProblem.REQUIRED)
        for name in sorted(required - chosen.keys())
    )
    issues.extend(
        AccountMappingIssue(name, AccountMappingProblem.UNKNOWN_SOURCE)
        for name in sorted(chosen.keys() - required)
    )
    if issues:
        raise InvalidAccountMappings(issues)
    if not chosen:
        return chosen

    eligible = await active_rub_account_ids(
        session, user_id=user_id, account_ids=set(chosen.values())
    )
    unavailable = [
        AccountMappingIssue(name, AccountMappingProblem.UNAVAILABLE)
        for name, account_id in chosen.items()
        if account_id not in eligible
    ]
    if unavailable:
        raise InvalidAccountMappings(unavailable)
    return chosen
