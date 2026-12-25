"""Preview and atomically cancel one immutable accepted workbook result."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import RetryableDatabaseError
from financeiq.db.financial_actions import insert_financial_action
from financeiq.db.locks import lock_financial_owner, lock_financial_rows
from financeiq.db.session import transaction
from financeiq.modules.accounts.repository import HistoryInterval
from financeiq.modules.accounts.service import history_affected_by_cancellation
from financeiq.modules.imports import cancellation_repository, history_repository
from financeiq.modules.imports.history import (
    ImportCancellationDetail,
    cancellation_detail,
)
from financeiq.modules.imports.models import ImportAttempt
from financeiq.modules.imports.preview_repository import list_mappings, read_attempt
from financeiq.modules.imports.preview_schemas import MappingItem
from financeiq.modules.transactions.contracts import CancellationRelationship
from financeiq.modules.transactions.service import (
    exclude_imported_facts,
    read_import_cancellation_relationships,
)
from financeiq.shared.financial_evidence import (
    ActionEvidence,
    EvidencePlan,
    canonical_financial_json,
)
from financeiq.shared.money import format_money

_PLAN_VERSION = 1
_SCHEMA_VERSION = 1


class ConfirmCancellationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    plan_version: Annotated[int, Field(strict=True, gt=0)]
    preview_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    confirm_cancellation: Annotated[bool, Field(strict=True)]
    reason: str

    @field_validator("reason")
    @classmethod
    def valid_reason(cls, value: str) -> str:
        value = value.strip()
        if not value or "\0" in value:
            raise ValueError("A cancellation reason is required.")
        return value

    @field_validator("confirm_cancellation")
    @classmethod
    def explicit_consent(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Explicit cancellation consent is required.")
        return value


class CancellationMovement(BaseModel):
    transaction_id: UUID
    account_id: UUID
    occurred_on: date
    amount: str


class CancellationAccountTotal(BaseModel):
    account_id: UUID
    count: int
    amount: str


class CancellationObservation(BaseModel):
    batch_id: UUID
    attempt_id: UUID
    transaction_id: UUID


class _CancellationEffects(BaseModel):
    batch_id: UUID
    attempt_id: UUID
    accepted_action_id: UUID
    mappings: list[MappingItem]
    excluded: list[CancellationMovement]
    preserved_links: list[CancellationMovement]
    excluded_totals: list[CancellationAccountTotal]
    preserved_link_totals: list[CancellationAccountTotal]
    history_confirmations: list[HistoryInterval]
    internal_relationships: list[CancellationRelationship]
    blocking_observations: list[CancellationObservation]
    blocking_relationships: list[CancellationRelationship]

    def is_unblocked(self) -> bool:
        return not (self.blocking_observations or self.blocking_relationships)


class CancellationPreview(_CancellationEffects):
    plan_version: int
    preview_digest: str
    can_cancel: bool


class CancellationConflict(Exception):
    def __init__(
        self,
        code: Literal[
            "preview_unavailable",
            "stale_preview",
            "cancellation_blocked",
            "cancellation_plan_conflict",
        ],
    ) -> None:
        self.code = code


def _totals(movements: list[CancellationMovement]) -> list[CancellationAccountTotal]:
    counts: Counter[UUID] = Counter()
    amounts: dict[UUID, Decimal] = defaultdict(Decimal)
    for movement in movements:
        counts[movement.account_id] += 1
        amounts[movement.account_id] += Decimal(movement.amount)
    return [
        CancellationAccountTotal(
            account_id=identity,
            count=counts[identity],
            amount=format_money(amounts[identity]),
        )
        for identity in sorted(counts)
    ]


async def _build_effects(
    session: AsyncSession, attempt: ImportAttempt
) -> _CancellationEffects:
    assert attempt.accepted_action_id is not None
    user_id, attempt_id = attempt.user_id, attempt.id
    mappings = await list_mappings(session, user_id, attempt_id)
    excluded: list[CancellationMovement] = []
    preserved: list[CancellationMovement] = []
    for (
        decision,
        fact,
        account,
        day,
        amount,
    ) in await cancellation_repository.accepted_movements(session, user_id, attempt_id):
        movement = CancellationMovement(
            transaction_id=fact,
            account_id=account,
            occurred_on=day,
            amount=format_money(amount),
        )
        (excluded if decision == "insert" else preserved).append(movement)

    excluded_ids = {movement.transaction_id for movement in excluded}
    observations = await cancellation_repository.external_observations(
        session, user_id, attempt_id, excluded_ids
    )
    relationships = await read_import_cancellation_relationships(
        session,
        user_id=user_id,
        accepted_action_id=attempt.accepted_action_id,
        excluded_ids=excluded_ids,
    )
    internal: list[CancellationRelationship] = []
    blocking: list[CancellationRelationship] = []
    for relationship in relationships:
        (
            internal if relationship.transaction_ids() <= excluded_ids else blocking
        ).append(relationship)

    coverage = await history_affected_by_cancellation(
        session,
        user_id=user_id,
        account_days={
            (movement.account_id, movement.occurred_on) for movement in excluded
        },
    )
    return _CancellationEffects(
        batch_id=attempt.batch_id,
        attempt_id=attempt_id,
        accepted_action_id=attempt.accepted_action_id,
        mappings=mappings,
        excluded=excluded,
        preserved_links=preserved,
        excluded_totals=_totals(excluded),
        preserved_link_totals=_totals(preserved),
        history_confirmations=coverage,
        internal_relationships=internal,
        blocking_observations=[
            CancellationObservation(
                batch_id=batch, attempt_id=other, transaction_id=fact
            )
            for batch, other, fact in observations
        ],
        blocking_relationships=blocking,
    )


def _evidence_plan(
    user_id: UUID, effects: _CancellationEffects
) -> tuple[EvidencePlan, bytes]:
    plan = EvidencePlan(
        user_id=user_id,
        action_type="import_cancel",
        account_id=None,
        source_attempt_id=effects.attempt_id,
        consents=["confirm_cancellation"],
        parameters={
            "excluded_ids": [
                str(movement.transaction_id) for movement in effects.excluded
            ],
            "reviewed_preview": effects.model_dump(mode="json"),
        },
    )
    digest = sha256(
        canonical_financial_json(
            plan.model_dump(mode="json")
            | {
                "plan_version": _PLAN_VERSION,
                "schema_version": _SCHEMA_VERSION,
            }
        )
    ).digest()
    return plan, digest


async def preview_cancellation(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> CancellationPreview:
    async with transaction(session, read_only_snapshot=True):
        view = await read_attempt(
            session, user_id, attempt_id, include_accepted_result=False
        )
        if view.record.status != "accepted" or view.cancellation_id is not None:
            raise CancellationConflict("preview_unavailable")
        effects = await _build_effects(session, view.record)
        _, digest = _evidence_plan(user_id, effects)
        return CancellationPreview(
            **effects.model_dump(),
            plan_version=_PLAN_VERSION,
            preview_digest=digest.hex(),
            can_cancel=effects.is_unblocked(),
        )


async def confirm_cancellation(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    request: ConfirmCancellationRequest,
) -> ImportCancellationDetail:
    try:
        return await _cancel_once(session, user_id, attempt_id, request)
    except RetryableDatabaseError:
        return await _cancel_once(session, user_id, attempt_id, request)


async def _cancel_once(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    request: ConfirmCancellationRequest,
) -> ImportCancellationDetail:
    async with transaction(session):
        await lock_financial_owner(session, user_id)
        view = await read_attempt(
            session, user_id, attempt_id, include_accepted_result=False
        )
        if view.cancellation_id is not None:
            saved = await history_repository.read_cancellation(
                session, user_id, attempt_id
            )
            assert saved is not None
            if (
                request.plan_version != saved.plan_version
                or request.preview_digest != saved.plan_digest.hex()
            ):
                raise CancellationConflict("cancellation_plan_conflict")
            return cancellation_detail(attempt_id, saved)
        if view.record.status != "accepted":
            raise CancellationConflict("preview_unavailable")

        effects = await _build_effects(session, view.record)
        excluded_ids = {movement.transaction_id for movement in effects.excluded}
        internal_transfers = {
            link.id
            for link in effects.internal_relationships
            if link.kind == "transfer"
        }
        # Discovery already runs under the common owner lock. Every financial writer
        # uses that lock, so the resulting plan is stable while we lock its write set.
        plan, digest = _evidence_plan(user_id, effects)
        if (
            request.plan_version != _PLAN_VERSION
            or request.preview_digest != digest.hex()
        ):
            raise CancellationConflict("stale_preview")
        if not effects.is_unblocked():
            raise CancellationConflict("cancellation_blocked")

        await lock_financial_rows(
            session,
            user_id,
            account_ids={
                mapping.account_id
                for mapping in effects.mappings
                if mapping.account_id is not None
            },
            batch_ids=(effects.batch_id,),
            attempt_ids=(attempt_id,),
            transaction_ids=excluded_ids
            | {movement.transaction_id for movement in effects.preserved_links},
            transfer_link_ids=internal_transfers,
        )
        excluded_json: list[JsonValue] = [
            str(movement.transaction_id) for movement in effects.excluded
        ]
        evidence = ActionEvidence(
            accepted_plan=plan,
            result={
                "excluded_ids": excluded_json,
                "preserved_link_ids": [
                    str(movement.transaction_id) for movement in effects.preserved_links
                ],
                "transaction_ids": excluded_json,
                "facts": [
                    movement.model_dump(mode="json", exclude={"amount"})
                    for movement in effects.excluded
                ],
                "excluded": [
                    movement.model_dump(mode="json") for movement in effects.excluded
                ],
                "revoked_history_confirmation_ids": [
                    str(value.confirmation_id)
                    for value in effects.history_confirmations
                ],
            },
        )
        action_id = await insert_financial_action(
            session,
            user_id=user_id,
            request_id=uuid4(),
            plan_version=_PLAN_VERSION,
            schema_version=_SCHEMA_VERSION,
            plan_digest=digest,
            evidence=evidence,
            reason=request.reason,
        )
        cancellation_id = uuid4()
        await cancellation_repository.record_cancellation(
            session,
            user_id=user_id,
            attempt_id=attempt_id,
            action_id=action_id,
            cancellation_id=cancellation_id,
        )
        await exclude_imported_facts(
            session,
            user_id=user_id,
            action_id=action_id,
            cancellation_id=cancellation_id,
            transaction_ids=excluded_ids,
            transfer_link_ids=internal_transfers,
        )
        saved = await history_repository.read_cancellation(session, user_id, attempt_id)
        assert saved is not None
        return cancellation_detail(attempt_id, saved)
