"""Transaction boundaries for account creation and reads."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.session import transaction
from financeiq.modules.accounts.models import Account
from financeiq.modules.accounts.repository import AccountRepository


async def list_accounts(session: AsyncSession, *, user_id: UUID) -> list[Account]:
    async with transaction(session):
        return await AccountRepository(session, user_id=user_id).list_accounts()


async def get_account(
    session: AsyncSession, *, user_id: UUID, account_id: UUID
) -> Account | None:
    async with transaction(session):
        return await AccountRepository(session, user_id=user_id).get_account(account_id)


async def create_account(session: AsyncSession, *, user_id: UUID, name: str) -> Account:
    async with transaction(session):
        return await AccountRepository(session, user_id=user_id).create_account(
            name=name
        )
