"""Account commands and their transaction boundaries."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import transaction
from financeiq.modules.accounts.models import Account
from financeiq.modules.accounts.repository import (
    AccountConfirmationStatus,
    AccountRepository,
    ConfirmedBalance,
    ConfirmedHistory,
    HistoryInterval,
)
from financeiq.modules.auth.service import get_profile_timezone
from financeiq.modules.transactions.queries import (
    ActiveFact,
    stream_active_facts,
    sum_active_fact_amount,
)
from financeiq.shared.financial_evidence import (
    ActionEvidence,
    EvidencePlan,
    canonical_financial_json,
)
from financeiq.shared.money import format_money

_PLAN_VERSION = 1
_SCHEMA_VERSION = 1


async def read_account_confirmation_statuses(
    session: AsyncSession, *, user_id: UUID, account_ids: set[UUID]
) -> list[AccountConfirmationStatus]:
    return await AccountRepository(
        session, user_id=user_id
    ).active_confirmation_statuses(account_ids)


async def history_affected_by_cancellation(
    session: AsyncSession, *, user_id: UUID, account_days: set[tuple[UUID, date]]
) -> list[HistoryInterval]:
    return await AccountRepository(session, user_id=user_id).history_covering_days(
        account_days
    )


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


class HistoryNotFound(Exception):
    """The confirmation is absent from the requested account."""


class HistoryConflict(Exception):
    """The review, request ID or confirmation state conflicts with the command."""


class InvalidHistoryDate(Exception):
    def __init__(self, field: Literal["start_date", "end_date"]) -> None:
        self.field = field


type BalanceStatus = Literal["confirmed", "estimated", "unknown"]
type BalanceUnavailableReason = Literal["no_anchor", "incomplete_history"]


@dataclass(frozen=True)
class BalanceDiscrepancy:
    previous_anchor: ConfirmedBalance
    estimated_balance: Decimal
    difference: Decimal


@dataclass(frozen=True)
class CalculatedBalance:
    balance_date: date
    amount: Decimal | None
    anchor: ConfirmedBalance | None
    status: BalanceStatus
    reason: BalanceUnavailableReason | None = None
    discrepancy: BalanceDiscrepancy | None = None


@dataclass(frozen=True)
class HistoryRange:
    start_date: date
    end_date: date

    def __post_init__(self) -> None:
        if self.start_date > self.end_date:
            raise InvalidHistoryDate("start_date")

    def evidence_dates(self) -> dict[str, JsonValue]:
        return {
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
        }


@dataclass(frozen=True)
class HistoryReviewPosition:
    after: tuple[date, UUID]
    facts_version: int
    facts_digest: str


@dataclass(frozen=True)
class HistoryReview:
    items: list[ActiveFact]
    facts_version: int
    facts_digest: str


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


def _plan_json(payload: dict[str, JsonValue]) -> bytes:
    return canonical_financial_json(
        payload | {"plan_version": _PLAN_VERSION, "schema_version": _SCHEMA_VERSION}
    )


def _plan_digest(payload: dict[str, JsonValue]) -> bytes:
    return sha256(_plan_json(payload)).digest()


async def _today_in_profile(session: AsyncSession, user_id: UUID) -> date:
    timezone = await get_profile_timezone(session, user_id)
    return datetime.now(UTC).astimezone(ZoneInfo(timezone)).date()


async def _validate_balance_date(
    session: AsyncSession, user_id: UUID, balance_date: date
) -> None:
    if balance_date >= await _today_in_profile(session, user_id):
        raise InvalidBalanceDate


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


async def read_balance(
    session: AsyncSession, *, user_id: UUID, account_id: UUID, balance_date: date
) -> CalculatedBalance:
    async with transaction(session, read_only_snapshot=True):
        return await calculate_balance(
            session, user_id=user_id, account_id=account_id, balance_date=balance_date
        )


async def calculate_balance(
    session: AsyncSession, *, user_id: UUID, account_id: UUID, balance_date: date
) -> CalculatedBalance:
    """Calculate an end-of-day balance in the caller's read-only snapshot."""
    repository = AccountRepository(session, user_id=user_id)
    if await repository.get_account(account_id) is None:
        raise AccountNotFound
    await _validate_balance_date(session, user_id, balance_date)

    anchor = await repository.latest_active_balance(account_id, balance_date)
    if anchor is None:
        return CalculatedBalance(
            balance_date, None, None, "unknown", reason="no_anchor"
        )
    if anchor.balance_date == balance_date:
        previous = await repository.latest_active_balance(
            account_id, balance_date, include_date=False
        )
        discrepancy = (
            await _compare_balance(
                session, user_id=user_id, confirmed=anchor, previous=previous
            )
            if previous is not None
            else None
        )
        return CalculatedBalance(
            balance_date, anchor.balance, anchor, "confirmed", discrepancy=discrepancy
        )

    amount = await _estimate_balance(
        session, user_id=user_id, anchor=anchor, balance_date=balance_date
    )
    if amount is None:
        return CalculatedBalance(
            balance_date, None, anchor, "unknown", reason="incomplete_history"
        )
    return CalculatedBalance(balance_date, amount, anchor, "estimated")


async def _compare_balance(
    session: AsyncSession,
    *,
    user_id: UUID,
    confirmed: ConfirmedBalance,
    previous: ConfirmedBalance,
) -> BalanceDiscrepancy | None:
    estimate = await _estimate_balance(
        session, user_id=user_id, anchor=previous, balance_date=confirmed.balance_date
    )
    if estimate is None or estimate == confirmed.balance:
        return None
    difference = _add_amounts(confirmed.balance, estimate.copy_negate())
    return BalanceDiscrepancy(previous, estimate, difference)


async def _estimate_balance(
    session: AsyncSession,
    *,
    user_id: UUID,
    anchor: ConfirmedBalance,
    balance_date: date,
) -> Decimal | None:
    bounds = HistoryRange(anchor.balance_date + timedelta(days=1), balance_date)
    coverage = await history_coverage(
        session, user_id=user_id, account_id=anchor.account_id, bounds=bounds
    )
    if coverage != [bounds]:
        return None

    movement_total = await sum_active_fact_amount(
        session,
        user_id=user_id,
        account_id=anchor.account_id,
        start_date=bounds.start_date,
        end_date=bounds.end_date,
    )
    return _add_amounts(anchor.balance, movement_total)


def _add_amounts(left: Decimal, right: Decimal) -> Decimal:
    # Both amounts are in whole kopecks. Allow one more digit for a carry.
    precision = max(len(left.as_tuple().digits), len(right.as_tuple().digits))
    with localcontext(prec=precision + 1):
        return left + right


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
            await _validate_balance_date(session, user_id, balance_date)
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


async def _validate_history_range(
    session: AsyncSession, user_id: UUID, bounds: HistoryRange
) -> None:
    if bounds.end_date >= await _today_in_profile(session, user_id):
        raise InvalidHistoryDate("end_date")


async def _scan_history_facts(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    bounds: HistoryRange,
    page_size: int,
) -> tuple[bytes, list[ActiveFact]]:
    # Hash the canonical JSON array incrementally to keep only the requested page.
    prefix, suffix = _plan_json(
        bounds.evidence_dates()
        | {
            "user_id": str(user_id),
            "account_id": str(account_id),
            "action_type": "confirm_history",
            "facts": [],
        }
    ).split(b'"facts":[]', 1)
    digest = sha256(prefix + b'"facts":[')
    separator = b""
    page: list[ActiveFact] = []
    async for fact in stream_active_facts(
        session,
        user_id=user_id,
        account_id=account_id,
        start_date=bounds.start_date,
        end_date=bounds.end_date,
    ):
        digest.update(separator)
        digest.update(
            canonical_financial_json(
                {
                    "transaction_id": str(fact.id),
                    "account_id": str(account_id),
                    "occurred_on": fact.occurred_on.isoformat(),
                    "amount": format_money(fact.amount),
                }
            )
        )
        separator = b","
        if len(page) < page_size:
            page.append(fact)
    digest.update(b"]" + suffix)
    return digest.digest(), page


async def review_history(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    bounds: HistoryRange,
    page_size: int,
    position: HistoryReviewPosition | None,
) -> HistoryReview:
    async with transaction(session, read_only_snapshot=True):
        repository = AccountRepository(session, user_id=user_id)
        account = await repository.get_account(account_id)
        if account is None:
            raise AccountNotFound
        await _validate_history_range(session, user_id, bounds)
        if position is None:
            digest, page = await _scan_history_facts(
                session,
                user_id=user_id,
                account_id=account_id,
                bounds=bounds,
                page_size=page_size,
            )
            return HistoryReview(page, account.facts_version, digest.hex())
        if position.facts_version != account.facts_version:
            raise HistoryConflict
        page = [
            fact
            async for fact in stream_active_facts(
                session,
                user_id=user_id,
                account_id=account_id,
                start_date=bounds.start_date,
                end_date=bounds.end_date,
                after=position.after,
                limit=page_size,
            )
        ]
        return HistoryReview(page, account.facts_version, position.facts_digest)


async def read_history_confirmation(
    session: AsyncSession, *, user_id: UUID, account_id: UUID, confirmation_id: UUID
) -> ConfirmedHistory:
    async with transaction(session):
        repository = AccountRepository(session, user_id=user_id)
        return await _require_history(repository, account_id, confirmation_id)


async def history_confirmations(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    after: tuple[date, UUID] | None,
    limit: int,
) -> list[ConfirmedHistory]:
    async with transaction(session):
        repository = AccountRepository(session, user_id=user_id)
        if await repository.get_account(account_id) is None:
            raise AccountNotFound
        return await repository.list_history_confirmations(
            account_id, after=after, limit=limit
        )


async def _require_history(
    repository: AccountRepository, account_id: UUID, confirmation_id: UUID
) -> ConfirmedHistory:
    record = await repository.get_history_confirmation(account_id, confirmation_id)
    if record is None:
        raise HistoryNotFound
    return record


async def confirm_history(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    request_id: UUID,
    bounds: HistoryRange,
    observed_facts_digest: str,
) -> ConfirmedHistory:
    parameters = bounds.evidence_dates() | {
        "observed_facts_digest": observed_facts_digest
    }
    async with transaction(session):
        repository, account = await _lock_account(session, user_id, account_id)
        saved = await repository.get_action(request_id)
        if saved is not None:
            if saved.account_id != account_id or saved.action_type != "confirm_history":
                raise HistoryConflict
            evidence = ActionEvidence.model_validate(saved.details)
            if any(
                evidence.accepted_plan.parameters.get(key) != value
                for key, value in parameters.items()
            ):
                raise HistoryConflict
            confirmation_id = UUID(str(evidence.result["confirmation_id"]))
            return await _require_history(repository, account_id, confirmation_id)

        await _validate_history_range(session, user_id, bounds)
        if await repository.has_active_history_confirmation(
            account_id, bounds.start_date, bounds.end_date
        ):
            raise HistoryConflict
        actual_digest, _ = await _scan_history_facts(
            session, user_id=user_id, account_id=account_id, bounds=bounds, page_size=0
        )
        if actual_digest.hex() != observed_facts_digest:
            raise HistoryConflict

        confirmation_id = uuid4()
        result = {"confirmation_id": str(confirmation_id)}
        plan = EvidencePlan(
            user_id=user_id,
            action_type="confirm_history",
            account_id=account_id,
            source_attempt_id=None,
            consents=["history_complete"],
            parameters=parameters
            | {
                "confirmation_id": str(confirmation_id),
                "observed_facts_version": account.facts_version,
            },
        )
        action_id = await repository.record_action(
            request_id=request_id,
            plan_version=_PLAN_VERSION,
            schema_version=_SCHEMA_VERSION,
            plan_digest=_plan_digest(plan.model_dump(mode="json")),
            evidence=ActionEvidence(accepted_plan=plan, result=result),
        )
        await repository.insert_history_confirmation(
            confirmation_id=confirmation_id,
            account_id=account_id,
            start_date=bounds.start_date,
            end_date=bounds.end_date,
            facts_version=account.facts_version,
            facts_digest=actual_digest,
            action_id=action_id,
        )
        return await _require_history(repository, account_id, confirmation_id)


async def revoke_history(
    session: AsyncSession,
    *,
    user_id: UUID,
    account_id: UUID,
    confirmation_id: UUID,
    request_id: UUID,
) -> ConfirmedHistory:
    result: dict[str, JsonValue] = {"confirmation_id": str(confirmation_id)}
    async with transaction(session):
        repository, _ = await _lock_account(session, user_id, account_id)
        saved = await repository.get_action(request_id)
        current = await _require_history(repository, account_id, confirmation_id)
        if saved is not None:
            if (
                saved.account_id != account_id
                or saved.action_type != "revoke_history"
                or ActionEvidence.model_validate(saved.details).result != result
            ):
                raise HistoryConflict
            return current
        if current.revoked_at is not None:
            raise HistoryConflict
        plan = EvidencePlan(
            user_id=user_id,
            action_type="revoke_history",
            account_id=account_id,
            source_attempt_id=None,
            consents=[],
            parameters=result,
        )
        action_id = await repository.record_action(
            request_id=request_id,
            plan_version=_PLAN_VERSION,
            schema_version=_SCHEMA_VERSION,
            plan_digest=_plan_digest(plan.model_dump(mode="json")),
            evidence=ActionEvidence(accepted_plan=plan, result=result),
            reason_code="user_revoked",
            reason="Withdrawn by the account owner.",
        )
        await repository.revoke_history_confirmation(
            account_id, confirmation_id, action_id=action_id
        )
        return await _require_history(repository, account_id, confirmation_id)


async def history_coverage(
    session: AsyncSession, *, user_id: UUID, account_id: UUID, bounds: HistoryRange
) -> list[HistoryRange]:
    """Read clipped, merged coverage in the caller's transaction."""
    repository = AccountRepository(session, user_id=user_id)
    intervals = await repository.active_history_intervals(
        account_id, bounds.start_date, bounds.end_date
    )
    coverage: list[HistoryRange] = []
    for start, end in intervals:
        interval = HistoryRange(
            max(start, bounds.start_date), min(end, bounds.end_date)
        )
        if coverage and interval.start_date.toordinal() <= (
            coverage[-1].end_date.toordinal() + 1
        ):
            previous = coverage[-1]
            coverage[-1] = HistoryRange(
                previous.start_date, max(previous.end_date, interval.end_date)
            )
        else:
            coverage.append(interval)
    return coverage
