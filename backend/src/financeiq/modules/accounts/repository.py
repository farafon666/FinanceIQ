"""Account persistence for one verified owner in the caller's transaction."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, func, insert, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from financeiq.db.financial_actions import FinancialAction
from financeiq.db.locks import lock_financial_owner
from financeiq.modules.accounts.models import Account
from financeiq.shared.financial_evidence import ActionEvidence


class AccountRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def list_accounts(self) -> list[Account]:
        statement = (
            select(Account).where(Account.user_id == self._user_id).order_by(Account.id)
        )
        return list(await self._session.scalars(statement))

    def _account_scope(self, account_id: UUID) -> ColumnElement[bool]:
        return (Account.user_id == self._user_id) & (Account.id == account_id)

    async def get_account(
        self, account_id: UUID, *, for_update: bool = False
    ) -> Account | None:
        statement = select(Account).where(self._account_scope(account_id))
        if for_update:
            statement = statement.with_for_update(key_share=True).execution_options(
                populate_existing=True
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

    async def rename_account(self, account_id: UUID, *, name: str) -> Account:
        statement = (
            update(Account)
            .where(self._account_scope(account_id))
            .values(name=name)
            .returning(Account)
        )
        return (await self._session.scalars(statement)).one()

    async def set_archived_at(
        self, account_id: UUID, archived_at: datetime | None
    ) -> None:
        await self._session.execute(
            update(Account)
            .where(self._account_scope(account_id))
            .values(archived_at=archived_at)
        )

    async def archive_time(self, account_id: UUID) -> datetime:
        statement = select(
            func.greatest(
                func.clock_timestamp(),
                Account.created_at,
                type_=DateTime(timezone=True),
            )
        ).where(self._account_scope(account_id))
        return (await self._session.scalars(statement)).one()

    async def archive_evidence_timestamps(
        self, before: datetime | None, after: datetime | None
    ) -> tuple[str | None, str | None]:
        # Match the JSON strings produced by the account trigger in this session.
        timestamp = DateTime(timezone=True)
        statement = select(
            func.to_jsonb(literal(before, type_=timestamp), type_=JSONB),
            func.to_jsonb(literal(after, type_=timestamp), type_=JSONB),
        )
        before_json, after_json = (await self._session.execute(statement)).one()
        return before_json, after_json

    async def get_action(self, request_id: UUID) -> FinancialAction | None:
        statement = select(FinancialAction).where(
            FinancialAction.user_id == self._user_id,
            FinancialAction.request_id == request_id,
        )
        return (await self._session.scalars(statement)).one_or_none()

    async def record_lifecycle_action(
        self,
        *,
        request_id: UUID,
        plan_version: int,
        schema_version: int,
        plan_digest: bytes,
        evidence: ActionEvidence,
    ) -> None:
        await self._session.execute(
            insert(FinancialAction).values(
                user_id=self._user_id,
                request_id=request_id,
                action_type=evidence.accepted_plan.action_type,
                account_id=evidence.accepted_plan.account_id,
                plan_version=plan_version,
                schema_version=schema_version,
                plan_digest=plan_digest,
                details=evidence.model_dump(mode="json"),
            )
        )
