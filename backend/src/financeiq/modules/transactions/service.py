"""Read, classify and record financial facts for a verified owner."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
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
    get_import_inserts,
    is_mixed_transfer_debit,
    mixed_transfer_debits,
)
from financeiq.modules.transactions.contracts import (
    BasicTransactionKind,
    CancellationRelationship,
    ConfirmUnlinkedRefund,
    ImportedTransfer,
    ImportFactDetails,
    InvalidImportedFact,
    LinkRefund,
    NewImportedFact,
    RefundChangeEffects,
    RefundChangePreview,
    RefundChangeResult,
    RefundChoice,
    RefundClassification,
    RefundConsent,
    RefundOriginal,
    TransferChangeConsent,
    TransferChangedSide,
    TransferChangeItem,
    TransferSide,
    UnlinkRefund,
)
from financeiq.modules.transactions.domain import (
    manual_category_direction,
    matches_kind_sign,
    refund_category_direction,
    valid_refund_original,
    valid_transfer_pair,
    validate_imported_facts,
)
from financeiq.modules.transactions.models import Transaction, TransferLink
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
    """A selected operation is absent from the owner's active scope."""


class TransferConfirmationConflict(Exception):
    """The request or current state conflicts with the transfer decision."""


class RefundChangeNotFound(Exception):
    """A selected operation or category is outside the owner's scope."""


class RefundChangeConflict(Exception):
    """The requested refund change conflicts with the current financial state."""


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

    def confirmation(self, revisions: dict[UUID, int]) -> TransferConfirmation:
        outgoing = self.outgoing_transaction_id
        incoming = self.incoming_transaction_id
        return TransferConfirmation(
            transfer_link_id=self.id,
            outgoing=TransferSide(outgoing, revisions[outgoing])
            if outgoing is not None
            else None,
            incoming=TransferSide(incoming, revisions[incoming])
            if incoming is not None
            else None,
        )


@dataclass(frozen=True)
class TransferChangePreview:
    current_link: TransferConfirmation
    proposed_outgoing_id: UUID | None
    proposed_incoming_id: UUID | None
    affected: list[TransferChangeItem]
    required_consents: list[TransferChangeConsent]
    preview_digest: str


@dataclass(frozen=True)
class TransferChangeResult:
    ended_transfer_link_id: UUID
    new_link: TransferConfirmation | None
    affected: list[TransferChangedSide]


class _TransferChangeEffects(BaseModel):
    ended_link: _ConfirmedTransferLink
    proposed_outgoing_id: UUID | None
    proposed_incoming_id: UUID | None
    affected: list[TransferChangeItem]


class _TransferChangeEvidence(BaseModel):
    ended_transfer_link_id: UUID
    transfer_links: list[_ConfirmedTransferLink]

    def result(self, states: dict[UUID, TransactionState]) -> TransferChangeResult:
        return TransferChangeResult(
            ended_transfer_link_id=self.ended_transfer_link_id,
            new_link=self.transfer_links[0].confirmation(
                {identity: state.revision for identity, state in states.items()}
            )
            if self.transfer_links
            else None,
            affected=[
                TransferChangedSide(identity, state.revision, state.kind)
                for identity, state in states.items()
            ],
        )


@dataclass(frozen=True)
class _TransferChangePlan:
    link: TransferLink
    facts: dict[UUID, Transaction]
    effects: _TransferChangeEffects
    consents: list[TransferChangeConsent]
    digest: str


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
        movement = movements.get(fact.source_movement_id)
        if (
            movement is None
            or movement.transaction_id != fact.id
            or movement.account_id != fact.account_id
            or movement.occurred_on != fact.occurred_on
            or movement.amount != fact.amount
            or movement.source_comment != fact.description
        ):
            raise InvalidImportedFact(
                "The fact does not match its prepared import insert."
            )
        if movement.mixed_transfer_debit and (
            fact.kind != "unclassified" or fact.final_kind
        ):
            raise InvalidImportedFact("A mixed transfer debit must be unclassified.")

    repository = TransactionRepository(session, user_id=user_id)
    await repository.insert_imported_facts(action_id=action_id, facts=facts)
    return tuple(fact.id for fact in facts)


async def read_import_fact_states(
    session: AsyncSession, *, user_id: UUID, transaction_ids: set[UUID]
) -> dict[UUID, TransactionState]:
    repository = TransactionRepository(session, user_id=user_id)
    return {
        fact.id: TransactionState.model_validate(fact, from_attributes=True)
        for fact in await repository.get_active_facts(transaction_ids)
    }


async def read_paired_import_transfer_sides(
    session: AsyncSession, *, user_id: UUID, transaction_ids: set[UUID]
) -> set[UUID]:
    return await TransactionRepository(session, user_id=user_id).paired_transfer_sides(
        transaction_ids
    )


async def read_import_fact_details(
    session: AsyncSession,
    *,
    user_id: UUID,
    transaction_ids: set[UUID],
    unlinked_ids: set[UUID],
) -> dict[UUID, ImportFactDetails]:
    repository = TransactionRepository(session, user_id=user_id)
    history = await repository.last_refund_originals(unlinked_ids)
    identities = transaction_ids | set(history.values())
    facts = await repository.get_active_facts(identities)
    totals = await repository.active_refund_totals(identities)
    mixed = await mixed_transfer_debits(
        session,
        user_id=user_id,
        movement_ids={fact.source_movement_id for fact in facts},
    )
    return {
        fact.id: ImportFactDetails(
            id=fact.id,
            account_id=fact.account_id,
            occurred_on=fact.occurred_on,
            amount=fact.amount,
            state=TransactionState.model_validate(fact, from_attributes=True),
            mixed_transfer_debit=fact.source_movement_id in mixed,
            refunded_amount=totals.get(fact.id, Decimal()),
            last_refund_original_id=history.get(fact.id),
        )
        for fact in facts
    }


async def import_financial_relationships(
    session: AsyncSession,
    *,
    user_id: UUID,
    action_id: UUID,
    changes: dict[UUID, TransactionState],
    links: Sequence[ImportedTransfer],
) -> None:
    if changes or links:
        repository = TransactionRepository(session, user_id=user_id)
        await repository.write_import_relationships(
            action_id=action_id, changes=changes, links=links
        )


async def read_import_cancellation_relationships(
    session: AsyncSession,
    *,
    user_id: UUID,
    accepted_action_id: UUID,
    excluded_ids: set[UUID],
) -> list[CancellationRelationship]:
    return await TransactionRepository(
        session, user_id=user_id
    ).import_cancellation_relationships(accepted_action_id, excluded_ids)


async def exclude_imported_facts(
    session: AsyncSession,
    *,
    user_id: UUID,
    action_id: UUID,
    cancellation_id: UUID,
    transaction_ids: set[UUID],
    transfer_link_ids: set[UUID],
) -> None:
    await TransactionRepository(session, user_id=user_id).exclude_imported_facts(
        action_id=action_id,
        cancellation_id=cancellation_id,
        transaction_ids=transaction_ids,
        transfer_link_ids=transfer_link_ids,
    )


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
                if (
                    saved.action_type != "set_category"
                    or await repository.has_action_conflict(saved.id)
                ):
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
                if (
                    saved.action_type != "set_kind"
                    or await repository.has_action_conflict(saved.id)
                ):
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
                if (
                    saved.action_type != "confirm_transfer"
                    or await repository.has_action_conflict(saved.id)
                ):
                    raise TransferConfirmationConflict
                plan = ActionEvidence.model_validate(saved.details).accepted_plan
                if plan.parameters.get("request") != request:
                    raise TransferConfirmationConflict
                links = plan.parameters.get("transfer_links")
                if not isinstance(links, list) or len(links) != 1:
                    raise TransferConfirmationConflict
                saved_link = _ConfirmedTransferLink.model_validate(links[0])
                return saved_link.confirmation(
                    {
                        side: (
                            await repository.get_action_state(saved.id, side)
                        ).revision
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
            if second is not None:
                _validate_transfer_pair(first, second)
            for fact, selection in zip(facts, selections, strict=True):
                if fact.revision != selection.revision or (
                    fact.category_id is not None and not clear_categories
                ):
                    raise TransferConfirmationConflict
                await _validate_available_transfer_side(session, repository, fact)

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
            return link.confirmation(
                {identity: state.revision for identity, state in states.items()}
            )

    try:
        return await confirm_once()
    except RetryableDatabaseError:
        return await confirm_once()


def _validate_transfer_pair(first: Transaction, second: Transaction) -> None:
    if not valid_transfer_pair(
        first.account_id, first.amount, second.account_id, second.amount
    ):
        raise TransferConfirmationConflict


async def _validate_available_transfer_side(
    session: AsyncSession, repository: TransactionRepository, fact: Transaction
) -> None:
    if (
        fact.kind in ("transfer", "refund")
        or await repository.has_active_refunds(fact.id)
        or await is_mixed_transfer_debit(
            session, user_id=fact.user_id, source_movement_id=fact.source_movement_id
        )
    ):
        raise TransferConfirmationConflict


async def preview_transfer_change(
    session: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    counterpart_id: UUID | None,
) -> TransferChangePreview:
    async with transaction(session, read_only_snapshot=True):
        repository = TransactionRepository(session, user_id=user_id)
        plan = await _prepare_transfer_change(
            session, repository, transaction_id, counterpart_id
        )
        effects = plan.effects
        return TransferChangePreview(
            current_link=effects.ended_link.confirmation(
                {item.id: item.revision for item in effects.affected}
            ),
            proposed_outgoing_id=effects.proposed_outgoing_id,
            proposed_incoming_id=effects.proposed_incoming_id,
            affected=effects.affected,
            required_consents=plan.consents,
            preview_digest=plan.digest,
        )


async def change_transfer(
    session: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    counterpart_id: UUID | None,
    request_id: UUID,
    preview_digest: str,
    own_accounts: bool = False,
    clear_categories: bool = False,
) -> TransferChangeResult:
    action_type: ActionType = (
        "unlink_transfer" if counterpart_id is None else "replace_transfer"
    )
    request: dict[str, JsonValue] = {
        "transaction_id": str(transaction_id),
        "counterpart_transaction_id": None
        if counterpart_id is None
        else str(counterpart_id),
        "preview_digest": preview_digest,
        "own_accounts": own_accounts,
        "clear_categories": clear_categories,
    }

    async def change_once() -> TransferChangeResult:
        async with transaction(session):
            await lock_financial_owner(session, user_id)
            repository = TransactionRepository(session, user_id=user_id)
            saved = await get_financial_action(
                session, user_id=user_id, request_id=request_id
            )
            if saved is not None:
                if (
                    saved.action_type != action_type
                    or await repository.has_action_conflict(saved.id)
                ):
                    raise TransferConfirmationConflict
                evidence = ActionEvidence.model_validate(saved.details)
                parameters = evidence.accepted_plan.parameters
                if parameters.get("request") != request:
                    raise TransferConfirmationConflict
                change = _TransferChangeEvidence.model_validate(parameters)
                return change.result(await repository.get_action_states(saved.id))

            plan = await _prepare_transfer_change(
                session, repository, transaction_id, counterpart_id
            )
            await lock_financial_rows(
                session,
                user_id,
                account_ids={fact.account_id for fact in plan.facts.values()},
                transaction_ids=plan.facts.keys(),
                transfer_link_ids=(plan.link.id,),
            )
            if (
                plan.digest != preview_digest
                or ("own_accounts" in plan.consents and not own_accounts)
                or ("clear_categories" in plan.consents and not clear_categories)
            ):
                raise TransferConfirmationConflict

            effects = plan.effects
            new_link = (
                _ConfirmedTransferLink(
                    id=uuid4(),
                    outgoing_transaction_id=effects.proposed_outgoing_id,
                    incoming_transaction_id=effects.proposed_incoming_id,
                )
                if counterpart_id is not None
                else None
            )
            change = _TransferChangeEvidence(
                ended_transfer_link_id=plan.link.id,
                transfer_links=[new_link] if new_link is not None else [],
            )
            action_id = await _insert_transaction_action(
                session,
                user_id=user_id,
                transaction_ids=tuple(plan.facts),
                request_id=request_id,
                action_type=action_type,
                account_id=plan.facts[transaction_id].account_id,
                parameters=change.model_dump(mode="json")
                | {"request": request, "effects": effects.model_dump(mode="json")},
                consents=plan.consents,
            )
            await repository.end_transfer(plan.link, action_id=action_id)
            states: dict[UUID, TransactionState] = {}
            if new_link is not None:
                outgoing, incoming = (
                    plan.facts[identity] for identity in new_link.transaction_ids
                )
                states = await repository.write_transfer(
                    link_id=new_link.id,
                    outgoing=outgoing,
                    incoming=incoming,
                    action_id=action_id,
                )
            for identity, fact in plan.facts.items():
                if identity not in states:
                    states[identity] = await repository.write_kind(
                        fact, kind="unclassified", action_id=action_id
                    )
            return change.result(
                {identity: states[identity] for identity in plan.facts}
            )

    try:
        return await change_once()
    except RetryableDatabaseError:
        return await change_once()


async def _prepare_transfer_change(
    session: AsyncSession,
    repository: TransactionRepository,
    transaction_id: UUID,
    counterpart_id: UUID | None,
) -> _TransferChangePlan:
    anchor = await repository.get_active_fact(transaction_id)
    if anchor is None:
        raise TransferConfirmationNotFound
    counterpart = None
    if counterpart_id is not None:
        counterpart = await repository.get_active_fact(counterpart_id)
        if counterpart is None:
            raise TransferConfirmationNotFound
    link = await repository.get_active_transfer_link(transaction_id)
    if link is None:
        raise TransferConfirmationConflict
    ended_link = _ConfirmedTransferLink.model_validate(link, from_attributes=True)
    facts = {anchor.id: anchor}
    for identity in ended_link.transaction_ids:
        if identity != anchor.id:
            previous_side = await repository.get_active_fact(identity)
            if previous_side is None:
                raise TransferConfirmationNotFound
            facts[identity] = previous_side

    outgoing, incoming = None, None
    consents: list[TransferChangeConsent] = []
    if counterpart is not None:
        _validate_transfer_pair(anchor, counterpart)
        await _validate_available_transfer_side(session, repository, counterpart)
        if await is_mixed_transfer_debit(
            session,
            user_id=anchor.user_id,
            source_movement_id=anchor.source_movement_id,
        ):
            raise TransferConfirmationConflict
        facts[counterpart.id] = counterpart
        outgoing, incoming = (
            (anchor.id, counterpart.id)
            if anchor.amount < 0
            else (counterpart.id, anchor.id)
        )
        consents.append("own_accounts")
        if counterpart.category_id is not None:
            consents.append("clear_categories")
    facts = dict(sorted(facts.items()))
    effects = _TransferChangeEffects(
        ended_link=ended_link,
        proposed_outgoing_id=outgoing,
        proposed_incoming_id=incoming,
        affected=[
            TransferChangeItem(
                id=fact.id,
                revision=fact.revision,
                account_id=fact.account_id,
                occurred_on=fact.occurred_on,
                amount=fact.amount,
                before_kind=fact.kind,
                after_kind="transfer"
                if fact.id in (outgoing, incoming)
                else "unclassified",
                before_category_id=fact.category_id,
            )
            for fact in facts.values()
        ],
    )
    digest = sha256(
        canonical_financial_json(
            {
                "user_id": str(anchor.user_id),
                "action_type": "unlink_transfer"
                if counterpart is None
                else "replace_transfer",
                "plan_version": _PLAN_VERSION,
                "schema_version": _SCHEMA_VERSION,
                "transaction_id": str(transaction_id),
                "counterpart_transaction_id": None
                if counterpart_id is None
                else str(counterpart_id),
                "effects": effects.model_dump(mode="json"),
                "consents": list(consents),
            }
        )
    ).hexdigest()
    return _TransferChangePlan(link, facts, effects, consents, digest)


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


@dataclass(frozen=True)
class _RefundPlan:
    fact: Transaction
    originals: tuple[Transaction, ...]
    effects: RefundChangeEffects
    historical_original: RefundOriginal | None
    digest: str


_REFUND_ACTIONS: dict[str, ActionType] = {
    "link": "link_refund",
    "unlink": "unlink_refund",
    "confirm_unlinked": "confirm_unlinked_refund",
}


async def preview_refund_change(
    session: AsyncSession, *, user_id: UUID, transaction_id: UUID, choice: RefundChoice
) -> RefundChangePreview:
    async with transaction(session, read_only_snapshot=True):
        repository = TransactionRepository(session, user_id=user_id)
        plan = await _prepare_refund_change(
            session, repository, user_id, transaction_id, choice
        )
        return RefundChangePreview.model_validate(
            plan.effects.model_dump() | {"preview_digest": plan.digest}
        )


async def change_refund(
    session: AsyncSession,
    *,
    user_id: UUID,
    transaction_id: UUID,
    choice: RefundChoice,
    request_id: UUID,
    preview_digest: str,
    accepted_consents: Sequence[RefundConsent],
) -> RefundChangeResult:
    action_type = _REFUND_ACTIONS[choice.operation]
    request: dict[str, JsonValue] = {
        "transaction_id": str(transaction_id),
        "choice": _refund_choice_parameters(choice),
        "preview_digest": preview_digest,
        "consents": [consent for consent in sorted(accepted_consents)],
    }
    category_id = (
        choice.category_id if isinstance(choice, ConfirmUnlinkedRefund) else None
    )

    async def change_once() -> RefundChangeResult:
        async with transaction(session):
            await lock_financial_owner(session, user_id)
            repository = TransactionRepository(session, user_id=user_id)
            saved = await get_financial_action(
                session, user_id=user_id, request_id=request_id
            )
            if saved is not None:
                if (
                    saved.action_type != action_type
                    or await repository.has_action_conflict(saved.id)
                ):
                    raise RefundChangeConflict
                parameters = ActionEvidence.model_validate(
                    saved.details
                ).accepted_plan.parameters
                if parameters.get("request") != request:
                    raise RefundChangeConflict
                effects = parameters["effects"]
                if not isinstance(effects, dict):
                    raise RefundChangeConflict
                classification = RefundClassification.model_validate(
                    effects.get("after")
                )
                state = await repository.get_action_state(saved.id, transaction_id)
                return _refund_change_result(
                    transaction_id, classification, state.revision
                )

            plan = await _prepare_refund_change(
                session, repository, user_id, transaction_id, choice
            )
            facts = (plan.fact, *plan.originals)
            await lock_financial_rows(
                session,
                user_id,
                account_ids={fact.account_id for fact in facts},
                category_ids=() if category_id is None else (category_id,),
                transaction_ids={fact.id for fact in facts},
            )
            required = plan.effects.required_consents
            if plan.digest != preview_digest or not set(required).issubset(
                accepted_consents
            ):
                raise RefundChangeConflict

            action_id = await _insert_transaction_action(
                session,
                user_id=user_id,
                transaction_ids=(transaction_id,),
                request_id=request_id,
                action_type=action_type,
                account_id=plan.fact.account_id,
                parameters={
                    "request": request,
                    "effects": plan.effects.model_dump(mode="json"),
                    "historical_original": plan.historical_original.model_dump(
                        mode="json"
                    )
                    if plan.historical_original is not None
                    else None,
                },
                consents=required,
            )
            state = await repository.write_refund(
                plan.fact,
                kind="unclassified" if isinstance(choice, UnlinkRefund) else "refund",
                original_id=plan.effects.after.refund_of_transaction_id,
                category_id=category_id,
                action_id=action_id,
            )
            return _refund_change_result(
                transaction_id, plan.effects.after, state.revision
            )

    try:
        return await change_once()
    except RetryableDatabaseError:
        return await change_once()


def _refund_choice_parameters(choice: RefundChoice) -> dict[str, JsonValue]:
    return choice.model_dump(
        mode="json", include={"operation", "original_transaction_id", "category_id"}
    )


def _refund_change_result(
    transaction_id: UUID, classification: RefundClassification, revision: int
) -> RefundChangeResult:
    return RefundChangeResult.model_validate(
        classification.model_dump() | {"id": transaction_id, "revision": revision}
    )


async def _prepare_refund_change(
    session: AsyncSession,
    repository: TransactionRepository,
    user_id: UUID,
    transaction_id: UUID,
    choice: RefundChoice,
) -> _RefundPlan:
    fact = await repository.get_active_fact(transaction_id)
    if fact is None:
        raise RefundChangeNotFound
    current = None
    if fact.refund_of_transaction_id is not None:
        current = await repository.get_active_fact(fact.refund_of_transaction_id)
        if current is None:
            raise RefundChangeNotFound
    proposed = None
    proposed_summary = None
    historical = None
    historical_summary = None
    consents: list[RefundConsent] = []

    if isinstance(choice, LinkRefund):
        proposed = await repository.get_active_fact(choice.original_transaction_id)
        if proposed is None:
            raise RefundChangeNotFound
        if proposed.id in (
            fact.id,
            fact.refund_of_transaction_id,
        ) or not valid_refund_original(
            fact.amount,
            fact.occurred_on,
            proposed.amount,
            proposed.occurred_on,
            proposed.kind,
        ):
            raise RefundChangeConflict
        proposed_summary = await _refund_original_summary(
            repository, proposed, transaction_id
        )
        if abs(fact.amount) > proposed_summary.available_amount:
            raise RefundChangeConflict
        after = RefundClassification(
            kind="refund",
            refund_of_transaction_id=proposed.id,
            category_id=proposed.category_id,
            category_origin="inherited",
        )
        if fact.category_id is not None:
            consents.append("clear_category")
    elif isinstance(choice, ConfirmUnlinkedRefund):
        if fact.kind != "unclassified":
            raise RefundChangeConflict
        if choice.category_id is not None:
            try:
                assignable = await is_category_assignable(
                    session,
                    user_id=user_id,
                    category_id=choice.category_id,
                    kind=refund_category_direction(fact.amount),
                    for_update=False,
                )
            except CategoryNotFound:
                raise RefundChangeNotFound from None
            if not assignable:
                raise RefundChangeConflict
        historical_id = await repository.last_refund_original_id(transaction_id)
        if historical_id is not None:
            historical = await repository.get_active_fact(historical_id)
        if historical is not None:
            historical_summary = await _refund_original_summary(
                repository, historical, transaction_id
            )
            if abs(fact.amount) > historical_summary.available_amount:
                raise RefundChangeConflict
        after = RefundClassification(
            kind="refund",
            category_id=choice.category_id,
            category_origin="manual",
            refund_warning="unverified_limit",
        )
        consents.extend(("unlinked_refund", "unverified_limit"))
    else:
        if fact.kind != "refund":
            raise RefundChangeConflict
        after = RefundClassification(kind="unclassified")

    if after.kind == "refund" and (
        fact.kind == "transfer"
        or await repository.has_active_refunds(fact.id)
        or await is_mixed_transfer_debit(
            session, user_id=user_id, source_movement_id=fact.source_movement_id
        )
    ):
        raise RefundChangeConflict

    state = TransactionState.model_validate(fact, from_attributes=True)
    before = RefundClassification(
        kind=state.kind,
        refund_of_transaction_id=state.refund_of_transaction_id,
        category_id=current.category_id if current is not None else state.category_id,
        category_origin="inherited" if current is not None else state.category_origin,
        categorization_rule_id=state.categorization_rule_id,
        refund_warning="unverified_limit"
        if state.kind == "refund" and current is None
        else None,
    )
    effects = RefundChangeEffects(
        id=fact.id,
        revision=fact.revision,
        account_id=fact.account_id,
        occurred_on=fact.occurred_on,
        amount=fact.amount,
        before=before,
        after=after,
        current_original=await _refund_original_summary(
            repository, current, transaction_id
        )
        if current is not None
        else None,
        proposed_original=proposed_summary,
        required_consents=consents,
    )
    digest = sha256(
        canonical_financial_json(
            {
                "user_id": str(user_id),
                "action_type": _REFUND_ACTIONS[choice.operation],
                "plan_version": _PLAN_VERSION,
                "schema_version": _SCHEMA_VERSION,
                "choice": _refund_choice_parameters(choice),
                "effects": effects.model_dump(mode="json"),
                "historical_original": historical_summary.model_dump(mode="json")
                if historical_summary is not None
                else None,
            }
        )
    ).hexdigest()
    return _RefundPlan(
        fact,
        tuple(
            original
            for original in (current, proposed, historical)
            if original is not None
        ),
        effects,
        historical_summary,
        digest,
    )


async def _refund_original_summary(
    repository: TransactionRepository, original: Transaction, refund_id: UUID
) -> RefundOriginal:
    returned = await repository.total_other_active_refunds(
        original.id, refund_id=refund_id
    )
    return RefundOriginal(
        id=original.id,
        revision=original.revision,
        account_id=original.account_id,
        occurred_on=original.occurred_on,
        amount=original.amount,
        available_amount=abs(original.amount) - returned,
    )
