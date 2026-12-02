"""Account commands and their transaction boundaries."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import transaction
from financeiq.modules.accounts.models import Account
from financeiq.modules.accounts.repository import AccountRepository, ConfirmedBalance
from financeiq.modules.auth.service import get_profile_timezone
from financeiq.shared.financial_evidence import ActionEvidence, EvidencePlan
from financeiq.shared.money import format_money

_PLAN_VERSION = 1
_SCHEMA_VERSION = 1


class AccountNotFound(Exception):
    """The account is absent from the current owner's scope."""


class AccountLifecycleConflict(Exception):
    """The request ID or current archive state conflicts with the command."""


class BalanceNotFound(Exception):
    """There is no current confirmation for the requested account and date."""


class BalanceConflict(Exception):
    """The request ID or current confirmation conflicts with the command."""


class InvalidBalanceDate(Exception):
    """The balance date has not ended in the owner's time zone."""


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


async def _lock_account(
    session: AsyncSession, user_id: UUID, account_id: UUID
) -> tuple[AccountRepository, Account]:
    await lock_financial_owner(session, user_id)
    repository = AccountRepository(session, user_id=user_id)
    account = await repository.get_account(account_id, for_update=True)
    if account is None:
        raise AccountNotFound
    return repository, account


async def rename_account(
    session: AsyncSession, *, user_id: UUID, account_id: UUID, name: str
) -> Account:
    async with transaction(session):
        repository, account = await _lock_account(session, user_id, account_id)
        if account.name == name:
            return account
        return await repository.rename_account(account_id, name=name)


def _lifecycle_digest(plan: EvidencePlan, before: datetime | None) -> bytes:
    payload = plan.model_dump(
        mode="json", exclude={"parameters": {"after_archived_at"}}
    )
    payload["parameters"]["before_archived_at"] = (
        None if before is None else before.astimezone(UTC).isoformat()
    )
    return _plan_digest(payload)


def _plan_digest(payload: dict[str, JsonValue]) -> bytes:
    payload.update(plan_version=_PLAN_VERSION, schema_version=_SCHEMA_VERSION)
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return sha256(encoded.encode("utf-8")).digest()


async def change_account_archive(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    request_id: UUID,
    archive: bool,
) -> datetime | None:
    action_type: Literal["archive_account", "restore_account"] = (
        "archive_account" if archive else "restore_account"
    )
    async with transaction(session):
        repository, account = await _lock_account(session, user_id, account_id)
        saved = await repository.get_action(request_id)
        if saved is not None:
            if saved.account_id != account_id or saved.action_type != action_type:
                raise AccountLifecycleConflict
            archived_at = ActionEvidence.model_validate(saved.details).result[
                "archived_at"
            ]
            if archived_at is None:
                return None
            if not isinstance(archived_at, str):
                raise ValueError("Invalid stored archive result.")
            return datetime.fromisoformat(archived_at)

        before = account.archived_at
        if archive == (before is not None):
            raise AccountLifecycleConflict
        after = await repository.archive_time(account_id) if archive else None
        before_json, after_json = await repository.archive_evidence_timestamps(
            before, after
        )
        plan = EvidencePlan(
            user_id=user_id,
            action_type=action_type,
            account_id=account_id,
            source_attempt_id=None,
            consents=[],
            parameters={
                "before_archived_at": before_json,
                "after_archived_at": after_json,
            },
        )
        await repository.record_action(
            request_id=request_id,
            plan_version=_PLAN_VERSION,
            schema_version=_SCHEMA_VERSION,
            plan_digest=_lifecycle_digest(plan, before),
            evidence=ActionEvidence(
                accepted_plan=plan,
                result={"account_id": str(account_id), "archived_at": after_json},
            ),
        )
        await repository.set_archived_at(account_id, after)
        return after


async def get_confirmed_balance(
    session: AsyncSession, *, user_id: UUID, account_id: UUID, balance_date: date
) -> ConfirmedBalance | None:
    async with transaction(session):
        return await AccountRepository(
            session, user_id=user_id
        ).get_balance_confirmation(account_id, balance_date)


async def _revoke_balance_for_correction(
    repository: AccountRepository,
    *,
    user_id: UUID,
    previous: ConfirmedBalance,
    replacement_id: UUID,
) -> None:
    target_id = str(previous.confirmation_id)
    plan = EvidencePlan(
        user_id=user_id,
        action_type="revoke_balance",
        account_id=previous.account_id,
        source_attempt_id=None,
        consents=[],
        parameters={
            "confirmation_id": target_id,
            "replacement_confirmation_id": str(replacement_id),
        },
    )
    action_id = await repository.record_action(
        request_id=uuid4(),
        plan_version=_PLAN_VERSION,
        schema_version=_SCHEMA_VERSION,
        plan_digest=_plan_digest(plan.model_dump(mode="json")),
        evidence=ActionEvidence(
            accepted_plan=plan, result={"confirmation_id": target_id}
        ),
        reason_code="balance_corrected",
        reason="Replaced by a corrected balance confirmation.",
    )
    await repository.revoke_balance_confirmation(
        previous.account_id, previous.confirmation_id, action_id=action_id
    )


async def write_balance_confirmation(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    balance_date: date,
    request_id: UUID,
    balance: Decimal,
    expected_confirmation_id: UUID | None,
) -> ConfirmedBalance:
    parameters: dict[str, JsonValue] = {
        "balance_date": balance_date.isoformat(),
        "balance": format_money(balance),
        "expected_confirmation_id": (
            None if expected_confirmation_id is None else str(expected_confirmation_id)
        ),
    }
    async with transaction(session):
        repository, _ = await _lock_account(session, user_id, account_id)
        saved = await repository.get_action(request_id)
        if saved is not None:
            if saved.account_id != account_id or saved.action_type != "confirm_balance":
                raise BalanceConflict
            evidence = ActionEvidence.model_validate(saved.details)
            confirmation_id = UUID(str(evidence.result["confirmation_id"]))
            if evidence.accepted_plan.parameters != parameters | {
                "confirmation_id": str(confirmation_id)
            }:
                raise BalanceConflict
        else:
            timezone = await get_profile_timezone(session, user_id)
            if balance_date >= datetime.now(UTC).astimezone(ZoneInfo(timezone)).date():
                raise InvalidBalanceDate
            current = await repository.get_balance_confirmation(
                account_id, balance_date
            )
            confirmation_id = uuid4()
            if expected_confirmation_id is None:
                if current is not None:
                    raise BalanceConflict
            else:
                if current is None:
                    raise BalanceNotFound
                if current.confirmation_id != expected_confirmation_id:
                    raise BalanceConflict
                await _revoke_balance_for_correction(
                    repository,
                    user_id=user_id,
                    previous=current,
                    replacement_id=confirmation_id,
                )

            plan = EvidencePlan(
                user_id=user_id,
                action_type="confirm_balance",
                account_id=account_id,
                source_attempt_id=None,
                consents=["eod_balance"],
                parameters=parameters | {"confirmation_id": str(confirmation_id)},
            )
            action_id = await repository.record_action(
                request_id=request_id,
                plan_version=_PLAN_VERSION,
                schema_version=_SCHEMA_VERSION,
                plan_digest=_plan_digest(plan.model_dump(mode="json")),
                evidence=ActionEvidence(
                    accepted_plan=plan, result={"confirmation_id": str(confirmation_id)}
                ),
            )
            await repository.insert_balance_confirmation(
                confirmation_id=confirmation_id,
                account_id=account_id,
                balance_date=balance_date,
                balance=balance,
                action_id=action_id,
            )

        confirmed = await repository.get_balance_confirmation(
            account_id, balance_date, confirmation_id=confirmation_id
        )
        if confirmed is None:
            raise RuntimeError("Stored balance confirmation is missing.")
        return confirmed
