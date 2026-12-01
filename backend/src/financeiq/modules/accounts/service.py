"""Account commands and their transaction boundaries."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import transaction
from financeiq.modules.accounts.models import Account
from financeiq.modules.accounts.repository import AccountRepository
from financeiq.shared.financial_evidence import ActionEvidence, EvidencePlan

_PLAN_VERSION = 1
_SCHEMA_VERSION = 1


class AccountNotFound(Exception):
    """The account is absent from the current owner's scope."""


class AccountLifecycleConflict(Exception):
    """The request ID or current archive state conflicts with the command."""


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
        await repository.record_lifecycle_action(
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
