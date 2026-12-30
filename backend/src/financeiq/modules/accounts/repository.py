"""Account persistence for one verified owner in the caller's transaction."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    Date,
    DateTime,
    Nullable,
    Select,
    Uuid,
    column,
    func,
    insert,
    literal,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from financeiq.db.financial_actions import (
    FinancialAction,
    get_financial_action,
    insert_financial_action,
)
from financeiq.db.locks import lock_financial_owner
from financeiq.modules.accounts.models import (
    Account,
    BalanceConfirmation,
    HistoryConfirmation,
)
from financeiq.shared.financial_evidence import ActionEvidence


@dataclass(frozen=True)
class ConfirmedBalance:
    confirmation_id: UUID
    account_id: UUID
    balance_date: date
    balance: Decimal
    confirmed_at: datetime


@dataclass(frozen=True)
class ConfirmedHistory:
    confirmation_id: UUID
    account_id: UUID
    start_date: date
    end_date: date
    confirmed_at: datetime
    revoked_at: datetime | None
    revocation_action_type: str | None


@dataclass(frozen=True)
class HistoryInterval:
    confirmation_id: UUID
    account_id: UUID
    start_date: date
    end_date: date


@dataclass(frozen=True)
class AccountConfirmationStatus:
    account_id: UUID
    has_balance: bool
    has_history: bool


class AccountRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def list_accounts(self) -> list[Account]:
        statement = (
            select(Account).where(Account.user_id == self._user_id).order_by(Account.id)
        )
        return list(await self._session.scalars(statement))

    async def active_confirmation_statuses(
        self, account_ids: set[UUID]
    ) -> list[AccountConfirmationStatus]:
        if not account_ids:
            return []
        balance = BalanceConfirmation
        history = HistoryConfirmation
        has_balance = (
            select(1)
            .where(
                balance.user_id == self._user_id,
                balance.account_id == Account.id,
                balance.revocation_action_id.is_(None),
            )
            .exists()
        )
        has_history = (
            select(1)
            .where(
                history.user_id == self._user_id,
                history.account_id == Account.id,
                history.revocation_action_id.is_(None),
            )
            .exists()
        )
        statement = (
            select(Account.id, has_balance, has_history)
            .where(Account.user_id == self._user_id, Account.id.in_(account_ids))
            .order_by(Account.id)
        )
        return [
            AccountConfirmationStatus(*row)
            for row in (await self._session.execute(statement)).tuples()
        ]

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
        return await get_financial_action(
            self._session, user_id=self._user_id, request_id=request_id
        )

    async def record_action(
        self,
        *,
        request_id: UUID,
        plan_version: int,
        schema_version: int,
        plan_digest: bytes,
        evidence: ActionEvidence,
        reason_code: str | None = None,
        reason: str | None = None,
    ) -> UUID:
        return await insert_financial_action(
            self._session,
            user_id=self._user_id,
            request_id=request_id,
            plan_version=plan_version,
            schema_version=schema_version,
            plan_digest=plan_digest,
            evidence=evidence,
            reason_code=reason_code,
            reason=reason,
        )

    def _balance_confirmations(
        self, account_id: UUID
    ) -> Select[tuple[UUID, UUID, date, Decimal, datetime]]:
        confirmation = BalanceConfirmation
        return (
            select(
                confirmation.id,
                confirmation.account_id,
                confirmation.balance_date,
                confirmation.balance,
                FinancialAction.created_at,
            )
            .join(
                FinancialAction,
                (FinancialAction.user_id == confirmation.user_id)
                & (FinancialAction.id == confirmation.confirmation_action_id),
            )
            .where(
                confirmation.user_id == self._user_id,
                confirmation.account_id == account_id,
            )
        )

    async def get_balance_confirmation(
        self,
        account_id: UUID,
        balance_date: date,
        *,
        confirmation_id: UUID | None = None,
    ) -> ConfirmedBalance | None:
        confirmation = BalanceConfirmation
        version = (
            confirmation.revocation_action_id.is_(None)
            if confirmation_id is None
            else confirmation.id == confirmation_id
        )
        statement = self._balance_confirmations(account_id).where(
            confirmation.balance_date == balance_date, version
        )
        row = (await self._session.execute(statement)).tuples().one_or_none()
        return None if row is None else ConfirmedBalance(*row)

    async def latest_active_balance(
        self, account_id: UUID, balance_date: date, *, include_date: bool = True
    ) -> ConfirmedBalance | None:
        confirmation = BalanceConfirmation
        date_limit = (
            confirmation.balance_date <= balance_date
            if include_date
            else confirmation.balance_date < balance_date
        )
        statement = (
            self._balance_confirmations(account_id)
            .where(
                date_limit,
                confirmation.revocation_action_id.is_(None),
            )
            .order_by(confirmation.balance_date.desc())
            .limit(1)
        )
        row = (await self._session.execute(statement)).tuples().one_or_none()
        return None if row is None else ConfirmedBalance(*row)

    async def insert_balance_confirmation(
        self,
        *,
        confirmation_id: UUID,
        account_id: UUID,
        balance_date: date,
        balance: Decimal,
        action_id: UUID,
    ) -> None:
        await self._session.execute(
            insert(BalanceConfirmation).values(
                id=confirmation_id,
                user_id=self._user_id,
                account_id=account_id,
                balance_date=balance_date,
                balance=balance,
                confirmation_action_id=action_id,
            )
        )

    async def revoke_balance_confirmation(
        self, account_id: UUID, confirmation_id: UUID, *, action_id: UUID
    ) -> None:
        await self._session.execute(
            update(BalanceConfirmation)
            .where(
                BalanceConfirmation.user_id == self._user_id,
                BalanceConfirmation.account_id == account_id,
                BalanceConfirmation.id == confirmation_id,
                BalanceConfirmation.revocation_action_id.is_(None),
            )
            .values(revocation_action_id=action_id)
        )

    def _history_scope(self, account_id: UUID) -> ColumnElement[bool]:
        confirmation = HistoryConfirmation
        return (confirmation.user_id == self._user_id) & (
            confirmation.account_id == account_id
        )

    def _history_with_actions(
        self, account_id: UUID
    ) -> Select[tuple[UUID, UUID, date, date, datetime, datetime | None, str | None]]:
        confirmation = HistoryConfirmation
        revocation = aliased(FinancialAction)
        return (
            select(
                confirmation.id,
                confirmation.account_id,
                confirmation.start_date,
                confirmation.end_date,
                FinancialAction.created_at,
                Nullable(revocation.created_at),
                Nullable(revocation.action_type),
            )
            .join(
                FinancialAction,
                (FinancialAction.user_id == confirmation.user_id)
                & (FinancialAction.id == confirmation.confirmation_action_id),
            )
            .outerjoin(
                revocation,
                (revocation.user_id == confirmation.user_id)
                & (revocation.id == confirmation.revocation_action_id),
            )
            .where(self._history_scope(account_id))
        )

    async def get_history_confirmation(
        self, account_id: UUID, confirmation_id: UUID
    ) -> ConfirmedHistory | None:
        statement = self._history_with_actions(account_id).where(
            HistoryConfirmation.id == confirmation_id
        )
        row = (await self._session.execute(statement)).tuples().one_or_none()
        return None if row is None else ConfirmedHistory(*row)

    async def list_history_confirmations(
        self, account_id: UUID, *, after: tuple[date, UUID] | None, limit: int
    ) -> list[ConfirmedHistory]:
        confirmation = HistoryConfirmation
        statement = (
            self._history_with_actions(account_id)
            .order_by(confirmation.start_date.desc(), confirmation.id.desc())
            .limit(limit)
        )
        if after is not None:
            statement = statement.where(
                tuple_(confirmation.start_date, confirmation.id) < after
            )
        rows = (await self._session.execute(statement)).tuples()
        return [ConfirmedHistory(*row) for row in rows]

    async def active_history_intervals(
        self, account_id: UUID, start_date: date, end_date: date
    ) -> list[tuple[date, date]]:
        confirmation = HistoryConfirmation
        statement = (
            select(confirmation.start_date, confirmation.end_date)
            .where(
                self._history_scope(account_id),
                confirmation.revocation_action_id.is_(None),
                confirmation.start_date <= end_date,
                confirmation.end_date >= start_date,
            )
            .order_by(confirmation.start_date, confirmation.end_date)
        )
        rows = (await self._session.execute(statement)).tuples()
        return [(start, end) for start, end in rows]

    async def history_covering_days(
        self, account_days: set[tuple[UUID, date]]
    ) -> list[HistoryInterval]:
        if not account_days:
            return []
        accounts, days = zip(*sorted(account_days), strict=True)
        affected = (
            func.unnest(
                literal(list(accounts), ARRAY(Uuid)), literal(list(days), ARRAY(Date))
            )
            .table_valued(column("account_id", Uuid), column("day", Date))
            .render_derived(name="affected")
        )
        coverage = HistoryConfirmation
        covered = (
            select(1)
            .select_from(affected)
            .where(
                affected.c.account_id == coverage.account_id,
                affected.c.day.between(coverage.start_date, coverage.end_date),
            )
            .exists()
        )
        statement = (
            select(
                coverage.id, coverage.account_id, coverage.start_date, coverage.end_date
            )
            .where(
                coverage.user_id == self._user_id,
                coverage.revocation_action_id.is_(None),
                covered,
            )
            .order_by(coverage.id)
        )
        return [
            HistoryInterval(*row)
            for row in (await self._session.execute(statement)).tuples()
        ]

    async def has_active_history_confirmation(
        self, account_id: UUID, start_date: date, end_date: date
    ) -> bool:
        confirmation = HistoryConfirmation
        active = select(confirmation.id).where(
            self._history_scope(account_id),
            confirmation.start_date == start_date,
            confirmation.end_date == end_date,
            confirmation.revocation_action_id.is_(None),
        )
        return bool(await self._session.scalar(select(active.exists())))

    async def insert_history_confirmation(
        self,
        *,
        confirmation_id: UUID,
        account_id: UUID,
        start_date: date,
        end_date: date,
        facts_version: int,
        facts_digest: bytes,
        action_id: UUID,
    ) -> None:
        await self._session.execute(
            insert(HistoryConfirmation).values(
                id=confirmation_id,
                user_id=self._user_id,
                account_id=account_id,
                start_date=start_date,
                end_date=end_date,
                observed_facts_version=facts_version,
                observed_facts_digest=facts_digest,
                confirmation_action_id=action_id,
            )
        )

    async def revoke_history_confirmation(
        self, account_id: UUID, confirmation_id: UUID, *, action_id: UUID
    ) -> None:
        await self._session.execute(
            update(HistoryConfirmation)
            .where(
                self._history_scope(account_id),
                HistoryConfirmation.id == confirmation_id,
                HistoryConfirmation.revocation_action_id.is_(None),
            )
            .values(revocation_action_id=action_id)
        )
