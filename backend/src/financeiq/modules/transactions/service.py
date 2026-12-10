"""Read, classify and record financial facts for a verified owner."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import RetryableDatabaseError
from financeiq.db.financial_actions import get_financial_action, insert_financial_action
from financeiq.db.locks import lock_financial_owner, lock_financial_rows
from financeiq.db.session import transaction
from financeiq.modules.accounts.queries import active_rub_account_ids
from financeiq.modules.categories.service import (
    CategoryNotFound,
    is_category_assignable,
)
from financeiq.modules.imports.queries import (
    ImportInsert,
    get_import_inserts,
    is_mixed_transfer_debit,
)
from financeiq.modules.transactions.contracts import (
    BasicTransactionKind,
    InvalidImportedFact,
    NewImportedFact,
    TransferSide,
)
from financeiq.modules.transactions.domain import (
    manual_category_direction,
    matches_kind_sign,
    validate_imported_facts,
)
from financeiq.modules.transactions.models import Transaction
from financeiq.modules.transactions.repository import (
    TransactionFilters,
    TransactionPage,
    TransactionRepository,
    TransactionView,
)
from financeiq.shared.financial_evidence import (
    ActionEvidence,
    ActionType,
    EvidencePlan,
    TransactionKind,
    TransactionState,
    canonical_financial_json,
)

_PLAN_VERSION = 1
_SCHEMA_VERSION = 1


class CategoryChangeNotFound(Exception):
    """The operation or category is absent from the owner's writable scope."""


class CategoryChangeConflict(Exception):
    """The request or current financial state conflicts with the change."""


class KindChangeNotFound(Exception):
    """The operation is absent from the owner's writable scope."""


class KindChangeConflict(Exception):
    """The request or current financial state conflicts with the change."""


class TransferConfirmationNotFound(Exception):
    """A selected operation is absent from the owner's writable scope."""


class TransferConfirmationConflict(Exception):
    """The request or current financial state conflicts with confirmation."""


@dataclass(frozen=True)
class TransactionCategoryChange:
    id: UUID
    category_id: UUID | None
    category_origin: str
    categorization_rule_id: UUID | None
    revision: int


@dataclass(frozen=True)
class TransactionKindChange(TransactionCategoryChange):
    kind: TransactionKind


@dataclass(frozen=True)
class TransferConfirmation:
    transfer_link_id: UUID
    outgoing: TransferSide | None
    incoming: TransferSide | None

    @property
    def status(self) -> Literal["matched", "unmatched"]:
        return "matched" if self.outgoing and self.incoming else "unmatched"


class _ConfirmedTransferLink(BaseModel):
    id: UUID
    outgoing_transaction_id: UUID | None
    incoming_transaction_id: UUID | None

    @property
    def transaction_ids(self) -> tuple[UUID, ...]:
        return tuple(
            side
            for side in (self.outgoing_transaction_id, self.incoming_transaction_id)
            if side is not None
        )

    def confirmation(
        self, states: dict[UUID, TransactionState]
    ) -> TransferConfirmation:
        outgoing = self.outgoing_transaction_id
        incoming = self.incoming_transaction_id
        return TransferConfirmation(
            transfer_link_id=self.id,
            outgoing=TransferSide(outgoing, states[outgoing].revision)
            if outgoing is not None
            else None,
            incoming=TransferSide(incoming, states[incoming].revision)
            if incoming is not None
            else None,
        )


async def create_imported_facts(
    session: AsyncSession,
    *,
    user_id: UUID,
    attempt_id: UUID,
    action_id: UUID,
    facts: Sequence[NewImportedFact],
) -> tuple[UUID, ...]:
    """Insert prepared facts and their audit in the coordinator's transaction."""
    await lock_financial_owner(session, user_id)
    if not facts:
        return ()

    facts = validate_imported_facts(facts, now=datetime.now(UTC))
    account_ids = {fact.account_id for fact in facts}
    if account_ids != await active_rub_account_ids(
        session, user_id=user_id, account_ids=account_ids
    ):
        raise InvalidImportedFact(
            "An imported fact requires an active own RUB account."
        )

    movements = await get_import_inserts(
        session,
        user_id=user_id,
        attempt_id=attempt_id,
        movement_ids={fact.source_movement_id for fact in facts},
    )
    for fact in facts:
        if movements.get(fact.source_movement_id) != ImportInsert(
            transaction_id=fact.id,
            account_id=fact.account_id,
            occurred_on=fact.occurred_on,
            amount=fact.amount,
            source_comment=fact.description,
        ):
            raise InvalidImportedFact(
                "The fact does not match its prepared import insert."
            )

    repository = TransactionRepository(session, user_id=user_id)
    await repository.insert_imported_facts(action_id=action_id, facts=facts)
    return tuple(fact.id for fact in facts)


async def get_transaction(
    session: AsyncSession, *, user_id: UUID, transaction_id: UUID
) -> TransactionView | None:
    async with transaction(session):
        repository = TransactionRepository(session, user_id=user_id)
        return await repository.get_transaction(transaction_id)


async def list_transactions(
    session: AsyncSession,
    *,
    user_id: UUID,
    filters: TransactionFilters,
    after: tuple[date, UUID] | None,
    limit: int,
) -> TransactionPage:
    async with transaction(session):
        repository = TransactionRepository(session, user_id=user_id)
        return await repository.list_transactions(
            filters=filters, after=after, limit=limit
        )


async def set_transaction_category(
    session: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    category_id: UUID | None,
    expected_revision: int,
    request_id: UUID,
) -> TransactionCategoryChange:
    parameters: dict[str, JsonValue] = {
        "transaction_id": str(transaction_id),
        "category_id": str(category_id) if category_id is not None else None,
        "expected_revision": expected_revision,
    }

    async def change_once() -> TransactionState:
        async with transaction(session):
            await lock_financial_owner(session, user_id)
            repository = TransactionRepository(session, user_id=user_id)
            saved = await get_financial_action(
                session, user_id=user_id, request_id=request_id
            )
            if saved is not None:
                if saved.action_type != "set_category":
                    raise CategoryChangeConflict
                evidence = ActionEvidence.model_validate(saved.details)
                if evidence.accepted_plan.parameters != parameters:
                    raise CategoryChangeConflict
                return await repository.get_action_state(saved.id, transaction_id)

            fact = await repository.get_active_fact(transaction_id)
            if fact is None:
                raise CategoryChangeNotFound
            try:
                await lock_financial_rows(
                    session,
                    user_id,
                    account_ids=(fact.account_id,),
                    category_ids=() if category_id is None else (category_id,),
                    transaction_ids=(transaction_id,),
                )
            except LookupError:
                raise CategoryChangeNotFound from None

            direction = manual_category_direction(
                fact.kind,
                amount=fact.amount,
                linked_refund=fact.refund_of_transaction_id is not None,
            )
            if direction is None or fact.revision != expected_revision:
                raise CategoryChangeConflict
            if fact.category_origin == "manual" and fact.category_id == category_id:
                return TransactionState.model_validate(fact, from_attributes=True)
            if category_id is not None:
                try:
                    assignable = await is_category_assignable(
                        session,
                        user_id=user_id,
                        category_id=category_id,
                        kind=direction,
                    )
                except CategoryNotFound:
                    raise CategoryChangeNotFound from None
                if not assignable:
                    raise CategoryChangeConflict

            action_id = await _insert_transaction_action(
                session,
                user_id=user_id,
                transaction_ids=(transaction_id,),
                request_id=request_id,
                action_type="set_category",
                account_id=fact.account_id,
                parameters=parameters,
            )
            return await repository.write_manual_category(
                fact, category_id=category_id, action_id=action_id
            )

    try:
        state = await change_once()
    except RetryableDatabaseError:
        state = await change_once()
    return TransactionCategoryChange(
        id=transaction_id,
        category_id=state.category_id,
        category_origin=state.category_origin,
        categorization_rule_id=state.categorization_rule_id,
        revision=state.revision,
    )


async def set_transaction_kind(
    session: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    kind: BasicTransactionKind,
    expected_revision: int,
    request_id: UUID,
    clear_category: bool = False,
) -> TransactionKindChange:
    parameters: dict[str, JsonValue] = {
        "transaction_id": str(transaction_id),
        "kind": kind,
        "expected_revision": expected_revision,
        "clear_category": clear_category,
    }

    async def change_once() -> TransactionState:
        async with transaction(session):
            await lock_financial_owner(session, user_id)
            repository = TransactionRepository(session, user_id=user_id)
            saved = await get_financial_action(
                session, user_id=user_id, request_id=request_id
            )
            if saved is not None:
                if saved.action_type != "set_kind":
                    raise KindChangeConflict
                evidence = ActionEvidence.model_validate(saved.details)
                if evidence.accepted_plan.parameters != parameters:
                    raise KindChangeConflict
                return await repository.get_action_state(saved.id, transaction_id)

            fact = await repository.get_active_fact(transaction_id)
            if fact is None:
                raise KindChangeNotFound
            await lock_financial_rows(
                session,
                user_id,
                account_ids=(fact.account_id,),
                transaction_ids=(transaction_id,),
            )
            if (
                fact.revision != expected_revision
                or fact.kind in ("transfer", "refund")
                or not matches_kind_sign(kind, fact.amount)
            ):
                raise KindChangeConflict
            if kind == "expense" and await is_mixed_transfer_debit(
                session, user_id=user_id, source_movement_id=fact.source_movement_id
            ):
                raise KindChangeConflict
            if fact.kind == kind:
                return TransactionState.model_validate(fact, from_attributes=True)
            if kind == "unclassified" and (
                (fact.category_id is not None and not clear_category)
                or await repository.has_active_refunds(transaction_id)
            ):
                raise KindChangeConflict

            action_id = await _insert_transaction_action(
                session,
                user_id=user_id,
                transaction_ids=(transaction_id,),
                request_id=request_id,
                action_type="set_kind",
                account_id=fact.account_id,
                parameters=parameters,
            )
            return await repository.write_kind(fact, kind=kind, action_id=action_id)

    try:
        state = await change_once()
    except RetryableDatabaseError:
        state = await change_once()
    return TransactionKindChange(
        id=transaction_id,
        kind=state.kind,
        category_id=state.category_id,
        category_origin=state.category_origin,
        categorization_rule_id=state.categorization_rule_id,
        revision=state.revision,
    )


async def confirm_transfer(
    session: AsyncSession,
    *,
    user_id: UUID,
    primary: TransferSide,
    request_id: UUID,
    own_accounts: bool,
    counterpart: TransferSide | None = None,
    clear_categories: bool = False,
) -> TransferConfirmation:
    if not own_accounts:
        raise TransferConfirmationConflict
    selections = (primary,) if counterpart is None else (primary, counterpart)
    request: dict[str, JsonValue] = {
        "transaction_id": str(primary.id),
        "expected_revision": primary.revision,
        "counterpart": None
        if counterpart is None
        else {
            "transaction_id": str(counterpart.id),
            "expected_revision": counterpart.revision,
        },
        "clear_categories": clear_categories,
    }

    async def confirm_once() -> TransferConfirmation:
        async with transaction(session):
            await lock_financial_owner(session, user_id)
            repository = TransactionRepository(session, user_id=user_id)
            saved = await get_financial_action(
                session, user_id=user_id, request_id=request_id
            )
            if saved is not None:
                if saved.action_type != "confirm_transfer":
                    raise TransferConfirmationConflict
                plan = ActionEvidence.model_validate(saved.details).accepted_plan
                if plan.parameters.get("request") != request:
                    raise TransferConfirmationConflict
                links = plan.parameters.get("transfer_links")
                if not isinstance(links, list) or len(links) != 1:
                    raise RuntimeError(
                        "Stored confirmation must contain one transfer link."
                    )
                saved_link = _ConfirmedTransferLink.model_validate(links[0])
                return saved_link.confirmation(
                    {
                        side: await repository.get_action_state(saved.id, side)
                        for side in saved_link.transaction_ids
                    }
                )

            facts: list[Transaction] = []
            for selection in selections:
                fact = await repository.get_active_fact(selection.id)
                if fact is None:
                    raise TransferConfirmationNotFound
                facts.append(fact)
            await lock_financial_rows(
                session,
                user_id,
                account_ids={fact.account_id for fact in facts},
                transaction_ids={fact.id for fact in facts},
            )

            first = facts[0]
            second = facts[1] if counterpart is not None else None
            if second is not None and (
                first.account_id == second.account_id or first.amount != -second.amount
            ):
                raise TransferConfirmationConflict
            for fact, selection in zip(facts, selections, strict=True):
                if (
                    fact.revision != selection.revision
                    or fact.kind in ("transfer", "refund")
                    or (fact.category_id is not None and not clear_categories)
                    or await repository.has_active_refunds(fact.id)
                    or await is_mixed_transfer_debit(
                        session,
                        user_id=user_id,
                        source_movement_id=fact.source_movement_id,
                    )
                ):
                    raise TransferConfirmationConflict

            outgoing, incoming = (
                (first, second) if first.amount < 0 else (second, first)
            )
            link = _ConfirmedTransferLink(
                id=uuid4(),
                outgoing_transaction_id=outgoing.id if outgoing is not None else None,
                incoming_transaction_id=incoming.id if incoming is not None else None,
            )
            action_id = await _insert_transaction_action(
                session,
                user_id=user_id,
                transaction_ids=link.transaction_ids,
                request_id=request_id,
                action_type="confirm_transfer",
                account_id=first.account_id,
                parameters={
                    "request": request,
                    "transfer_links": [link.model_dump(mode="json")],
                },
                consents=("own_accounts",),
            )
            states = await repository.write_transfer(
                link_id=link.id,
                outgoing=outgoing,
                incoming=incoming,
                action_id=action_id,
            )
            return link.confirmation(states)

    try:
        return await confirm_once()
    except RetryableDatabaseError:
        return await confirm_once()


async def _insert_transaction_action(
    session: AsyncSession,
    *,
    user_id: UUID,
    transaction_ids: Sequence[UUID],
    request_id: UUID,
    action_type: ActionType,
    account_id: UUID,
    parameters: dict[str, JsonValue],
    consents: Sequence[str] = (),
) -> UUID:
    plan = EvidencePlan(
        user_id=user_id,
        action_type=action_type,
        account_id=account_id,
        source_attempt_id=None,
        consents=list(consents),
        parameters=parameters,
    )
    digest = sha256(
        canonical_financial_json(
            plan.model_dump(mode="json")
            | {"plan_version": _PLAN_VERSION, "schema_version": _SCHEMA_VERSION}
        )
    ).digest()
    return await insert_financial_action(
        session,
        user_id=user_id,
        request_id=request_id,
        plan_version=_PLAN_VERSION,
        schema_version=_SCHEMA_VERSION,
        plan_digest=digest,
        evidence=ActionEvidence(
            accepted_plan=plan,
            result={"transaction_ids": [str(identity) for identity in transaction_ids]},
        ),
    )
