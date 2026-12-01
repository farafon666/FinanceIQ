"""Account persistence for one verified owner in the caller's transaction."""

from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner
from financeiq.modules.accounts.models import Account


class AccountRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def list_accounts(self) -> list[Account]:
        statement = (
            select(Account).where(Account.user_id == self._user_id).order_by(Account.id)
        )
        return list(await self._session.scalars(statement))

    async def get_account(self, account_id: UUID) -> Account | None:
        statement = select(Account).where(
            Account.user_id == self._user_id, Account.id == account_id
        )
        return (await self._session.scalars(statement)).one_or_none()

    async def create_account(self, *, name: str) -> Account:
        await lock_financial_owner(self._session, self._user_id)
        statement = (
            insert(Account)
            .values(user_id=self._user_id, name=name, currency_code="RUB")
            .returning(Account)
        )
        account: Account = (await self._session.scalars(statement)).one()
        return account
