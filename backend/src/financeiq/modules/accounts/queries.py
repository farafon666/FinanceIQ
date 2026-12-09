"""Scoped account lookup for new imported facts."""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.accounts.models import Account


async def active_rub_account_ids(
    session: AsyncSession, *, user_id: UUID, account_ids: Collection[UUID]
) -> set[UUID]:
    statement = select(Account.id).where(
        Account.user_id == user_id,
        Account.id.in_(account_ids),
        Account.archived_at.is_(None),
        Account.currency_code == "RUB",
    )
    return set(await session.scalars(statement))
