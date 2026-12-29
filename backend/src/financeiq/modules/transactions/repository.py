"""Store and read transactions for a verified owner in the caller's transaction."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Select,
    Uuid,
    and_,
    any_,
    case,
    cast,
    func,
    insert,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from financeiq.db.financial_actions import FinancialActionTransaction
from financeiq.modules.transactions.contracts import (
    BasicTransactionKind,
    CancellationRelationship,
    ImportedTransfer,
    InvalidImportedFact,
    NewImportedFact,
)
from financeiq.modules.transactions.models import Transaction, TransferLink
from financeiq.shared.financial_evidence import TransactionKind, TransactionState

_original = aliased(Transaction, name="refund_original")
_inherits_category = Transaction.refund_of_transaction_id.is_not(None)
_effective_category_id = case(
    (_inherits_category, _original.category_id),
    else_=Transaction.category_id,
)


@dataclass(frozen=True)
class TransactionView:
    id: UUID
    account_id: UUID
    occurred_on: date
    amount: Decimal
    description: str
    kind: str
    category_id: UUID | None
    category_origin: str
    categorization_rule_id: UUID | None
    revision: int
    refund_of_transaction_id: UUID | None

    @property
    def refund_warning(self) -> Literal["unverified_limit"] | None:
        if self.kind == "refund" and self.refund_of_transaction_id is None:
            return "unverified_limit"
        return None


@dataclass(frozen=True)
class TransactionFilters:
    start_date: date | None = None
    end_date: date | None = None
    account_id: UUID | None = None
    category_id: UUID | None = None
    kind: TransactionKind | None = None


_NO_FILTERS = TransactionFilters()


@dataclass(frozen=True)
class TransactionPage:
    items: list[TransactionView]
    next_position: tuple[date, UUID] | None


class TransactionRepository:
    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def insert_imported_facts(
        self, *, action_id: UUID, facts: Sequence[NewImportedFact]
    ) -> None:
        records = [
            Transaction(
                id=fact.id,
                user_id=self._user_id,
                account_id=fact.account_id,
                source_movement_id=fact.source_movement_id,
                occurred_on=fact.occurred_on,
                amount=fact.amount,
                description=fact.description,
                kind=fact.final_kind or fact.kind,
                category_id=fact.category_id,
                category_origin=fact.category_origin,
                categorization_rule_id=fact.categorization_rule_id,
                refund_of_transaction_id=fact.refund_of_transaction_id,
                refund_action_id=action_id if fact.final_kind == "refund" else None,
                last_action_id=action_id,
            )
            for fact in facts
        ]
        self._session.add_all(record for record in records if record.kind != "refund")
        await self._session.flush()
        self._session.add_all(record for record in records if record.kind == "refund")
        await self._session.flush()
        self._session.add_all(
            FinancialActionTransaction(
                user_id=self._user_id,
                action_id=action_id,
                transaction_id=record.id,
                before_state={},
                after_state=TransactionState.model_validate(
                    record, from_attributes=True
                ).model_dump(mode="json"),
            )
            for record in records
        )
        await self._session.flush()

    async def get_active_fact(self, transaction_id: UUID) -> Transaction | None:
        statement = (
            select(Transaction)
            .where(
                Transaction.id == transaction_id,
                Transaction.user_id == self._user_id,
                Transaction.cancelled_by_id.is_(None),
            )
            .execution_options(populate_existing=True)
        )
        return (await self._session.scalars(statement)).one_or_none()

    async def get_active_facts(
        self, transaction_ids: set[UUID]
    ) -> Sequence[Transaction]:
        if not transaction_ids:
            return ()
        return (
            await self._session.scalars(
                select(Transaction)
                .where(
                    Transaction.user_id == self._user_id,
                    Transaction.id.in_(transaction_ids),
                    Transaction.cancelled_by_id.is_(None),
                )
                .execution_options(populate_existing=True)
            )
        ).all()

    async def get_action_state(
        self, action_id: UUID, transaction_id: UUID
    ) -> TransactionState:
        statement = select(FinancialActionTransaction.after_state).where(
            FinancialActionTransaction.user_id == self._user_id,
            FinancialActionTransaction.action_id == action_id,
            FinancialActionTransaction.transaction_id == transaction_id,
        )
        state = (await self._session.scalars(statement)).one()
        return TransactionState.model_validate(state)

    async def has_action_conflict(self, action_id: UUID) -> bool:
        return bool(
            await self._session.scalar(
                select(
                    func.public.has_transaction_action_conflict(
                        self._user_id, action_id
                    )
                )
            )
        )

    async def get_action_states(self, action_id: UUID) -> dict[UUID, TransactionState]:
        statement = (
            select(
                FinancialActionTransaction.transaction_id,
                FinancialActionTransaction.after_state,
            )
            .where(
                FinancialActionTransaction.user_id == self._user_id,
                FinancialActionTransaction.action_id == action_id,
            )
            .order_by(FinancialActionTransaction.transaction_id)
        )
        return {
            identity: TransactionState.model_validate(state)
            for identity, state in (await self._session.execute(statement)).tuples()
        }

    async def has_active_refunds(self, original_id: UUID) -> bool:
        refunds = select(Transaction.id).where(
            Transaction.user_id == self._user_id,
            Transaction.refund_of_transaction_id == original_id,
            Transaction.cancelled_by_id.is_(None),
        )
        return bool(await self._session.scalar(select(refunds.exists())))

    async def active_refund_totals(
        self, original_ids: set[UUID]
    ) -> dict[UUID, Decimal]:
        if not original_ids:
            return {}
        statement = (
            select(
                Transaction.refund_of_transaction_id,
                func.sum(func.abs(Transaction.amount)),
            )
            .where(
                Transaction.user_id == self._user_id,
                Transaction.refund_of_transaction_id.in_(original_ids),
                Transaction.cancelled_by_id.is_(None),
            )
            .group_by(Transaction.refund_of_transaction_id)
        )
        return {
            original_id: amount
            for original_id, amount in (await self._session.execute(statement)).tuples()
            if original_id is not None
        }

    async def last_refund_originals(self, refund_ids: set[UUID]) -> dict[UUID, UUID]:
        if not refund_ids:
            return {}
        after = FinancialActionTransaction.after_state
        original_id = after["refund_of_transaction_id"].as_string()
        identity = FinancialActionTransaction.transaction_id
        statement = (
            select(identity, original_id)
            .where(
                FinancialActionTransaction.user_id == self._user_id,
                identity.in_(refund_ids),
                original_id.is_not(None),
            )
            .distinct(identity)
            .order_by(identity, cast(after["revision"].as_string(), BigInteger).desc())
        )
        return {
            fact_id: UUID(original)
            for fact_id, original in (await self._session.execute(statement)).tuples()
            if original is not None
        }

    async def total_other_active_refunds(
        self, original_id: UUID, *, refund_id: UUID
    ) -> Decimal:
        statement = select(func.sum(func.abs(Transaction.amount))).where(
            Transaction.user_id == self._user_id,
            Transaction.refund_of_transaction_id == original_id,
            Transaction.cancelled_by_id.is_(None),
            Transaction.id != refund_id,
        )
        total: Decimal | None = await self._session.scalar(statement)
        return total if total is not None else Decimal("0.00")

    async def last_refund_original_id(self, refund_id: UUID) -> UUID | None:
        after = FinancialActionTransaction.after_state
        original_id = after["refund_of_transaction_id"].as_string()
        statement = (
            select(original_id)
            .where(
                FinancialActionTransaction.user_id == self._user_id,
                FinancialActionTransaction.transaction_id == refund_id,
                original_id.is_not(None),
            )
            .order_by(cast(after["revision"].as_string(), BigInteger).desc())
            .limit(1)
        )
        value = await self._session.scalar(statement)
        return UUID(value) if value is not None else None

    async def get_active_transfer_link(
        self, transaction_id: UUID
    ) -> TransferLink | None:
        statement = (
            select(TransferLink)
            .where(
                TransferLink.user_id == self._user_id,
                TransferLink.ended_by_action_id.is_(None),
                TransferLink.cancelled_by_id.is_(None),
                or_(
                    TransferLink.outgoing_transaction_id == transaction_id,
                    TransferLink.incoming_transaction_id == transaction_id,
                ),
            )
            .execution_options(populate_existing=True)
        )
        return (await self._session.scalars(statement)).one_or_none()

    async def paired_transfer_sides(self, transaction_ids: set[UUID]) -> set[UUID]:
        if not transaction_ids:
            return set()
        ids = literal(sorted(transaction_ids), ARRAY(Uuid))
        link = TransferLink
        rows = await self._session.execute(
            select(link.outgoing_transaction_id, link.incoming_transaction_id).where(
                link.user_id == self._user_id,
                link.ended_by_action_id.is_(None),
                link.cancelled_by_id.is_(None),
                link.outgoing_transaction_id.is_not(None),
                link.incoming_transaction_id.is_not(None),
                or_(
                    link.outgoing_transaction_id == any_(ids),
                    link.incoming_transaction_id == any_(ids),
                ),
            )
        )
        return {
            side
            for pair in rows.tuples()
            for side in pair
            if side is not None and side in transaction_ids
        }

    async def end_transfer(self, link: TransferLink, *, action_id: UUID) -> None:
        link.ended_by_action_id = action_id
        # Release the old sides' active unique keys before inserting a replacement.
        await self._session.flush()

    async def write_manual_category(
        self, fact: Transaction, *, category_id: UUID | None, action_id: UUID
    ) -> TransactionState:
        before = TransactionState.model_validate(fact, from_attributes=True)
        fact.category_id = category_id
        fact.category_origin = "manual"
        fact.categorization_rule_id = None
        return await self._record_change(fact, before, action_id=action_id)

    async def write_kind(
        self, fact: Transaction, *, kind: BasicTransactionKind, action_id: UUID
    ) -> TransactionState:
        before = TransactionState.model_validate(fact, from_attributes=True)
        fact.kind = kind
        if kind == "unclassified":
            fact.category_id = None
            fact.category_origin = "none"
            fact.categorization_rule_id = None
        return await self._record_change(fact, before, action_id=action_id)

    async def write_refund(
        self,
        fact: Transaction,
        *,
        kind: Literal["refund", "unclassified"],
        original_id: UUID | None,
        category_id: UUID | None,
        action_id: UUID,
    ) -> TransactionState:
        before = TransactionState.model_validate(fact, from_attributes=True)
        fact.kind = kind
        fact.refund_of_transaction_id = original_id
        fact.refund_action_id = action_id if kind == "refund" else None
        fact.category_id = category_id
        fact.category_origin = (
            "manual" if kind == "refund" and original_id is None else "none"
        )
        fact.categorization_rule_id = None
        return await self._record_change(fact, before, action_id=action_id)

    async def write_transfer(
        self,
        *,
        link_id: UUID,
        outgoing: Transaction | None,
        incoming: Transaction | None,
        action_id: UUID,
    ) -> dict[UUID, TransactionState]:
        self._session.add(
            TransferLink(
                id=link_id,
                user_id=self._user_id,
                outgoing_transaction_id=outgoing.id if outgoing is not None else None,
                incoming_transaction_id=incoming.id if incoming is not None else None,
                confirmation_action_id=action_id,
            )
        )
        states: dict[UUID, TransactionState] = {}
        for fact in (outgoing, incoming):
            if fact is None:
                continue
            before = TransactionState.model_validate(fact, from_attributes=True)
            fact.kind = "transfer"
            fact.category_id = None
            fact.category_origin = "none"
            fact.categorization_rule_id = None
            states[fact.id] = await self._record_change(
                fact, before, action_id=action_id
            )
        return states

    async def write_import_relationships(
        self,
        *,
        action_id: UUID,
        changes: dict[UUID, TransactionState],
        links: Sequence[ImportedTransfer],
    ) -> None:
        records = {fact.id: fact for fact in await self.get_active_facts(set(changes))}
        if records.keys() != changes.keys():
            raise InvalidImportedFact("A selected fact is no longer active.")
        for identity, after in changes.items():
            fact = records[identity]
            before = TransactionState.model_validate(fact, from_attributes=True)
            if before.revision + 1 != after.revision:
                raise InvalidImportedFact("A selected fact has changed.")
            fact.kind = after.kind
            fact.category_id = after.category_id
            fact.category_origin = after.category_origin
            fact.categorization_rule_id = after.categorization_rule_id
            fact.refund_of_transaction_id = after.refund_of_transaction_id
            fact.refund_action_id = after.refund_action_id
            await self._record_change(fact, before, action_id=action_id)
        self._session.add_all(
            TransferLink(
                id=link.id,
                user_id=self._user_id,
                outgoing_transaction_id=link.outgoing_transaction_id,
                incoming_transaction_id=link.incoming_transaction_id,
                confirmation_action_id=action_id,
            )
            for link in links
        )
        await self._session.flush()

    async def import_cancellation_relationships(
        self, accepted_action_id: UUID, excluded_ids: set[UUID]
    ) -> list[CancellationRelationship]:
        ids = literal(sorted(excluded_ids), ARRAY(Uuid))
        link = TransferLink
        transfers = (
            select(link.id, link.outgoing_transaction_id, link.incoming_transaction_id)
            .where(
                link.user_id == self._user_id,
                link.cancelled_by_id.is_(None),
                link.ended_by_action_id.is_(None),
                or_(
                    link.outgoing_transaction_id == any_(ids),
                    link.incoming_transaction_id == any_(ids),
                    link.confirmation_action_id == accepted_action_id,
                ),
            )
            .order_by(link.id)
        )
        fact = Transaction
        refunds = (
            select(fact.id, fact.refund_of_transaction_id)
            .where(
                fact.user_id == self._user_id,
                fact.kind == "refund",
                fact.cancelled_by_id.is_(None),
                or_(
                    and_(
                        fact.refund_of_transaction_id.is_not(None), fact.id == any_(ids)
                    ),
                    fact.refund_of_transaction_id == any_(ids),
                    fact.refund_action_id == accepted_action_id,
                ),
            )
            .order_by(fact.id)
        )
        return [
            CancellationRelationship("transfer", identity, outgoing, incoming)
            for identity, outgoing, incoming in (
                await self._session.execute(transfers)
            ).tuples()
        ] + [
            CancellationRelationship("refund", identity, identity, original)
            for identity, original in (await self._session.execute(refunds)).tuples()
        ]

    async def exclude_imported_facts(
        self,
        *,
        action_id: UUID,
        cancellation_id: UUID,
        transaction_ids: set[UUID],
        transfer_link_ids: set[UUID],
    ) -> None:
        if not transaction_ids:
            return
        before = {
            fact.id: TransactionState.model_validate(fact, from_attributes=True)
            for fact in await self.get_active_facts(transaction_ids)
        }
        if before.keys() != transaction_ids:
            raise InvalidImportedFact("A fact to exclude is no longer active.")
        if transfer_link_ids:
            link = TransferLink
            ended = await self._session.scalars(
                update(link)
                .where(
                    link.user_id == self._user_id,
                    link.id.in_(transfer_link_ids),
                    link.cancelled_by_id.is_(None),
                    link.ended_by_action_id.is_(None),
                )
                .values(cancelled_by_id=cancellation_id)
                .returning(link.id)
            )
            if set(ended) != transfer_link_ids:
                raise InvalidImportedFact("A transfer to exclude is no longer active.")

        fact = Transaction
        updated = await self._session.scalars(
            update(fact)
            .where(
                fact.user_id == self._user_id,
                fact.id.in_(transaction_ids),
                fact.cancelled_by_id.is_(None),
            )
            .values(cancelled_by_id=cancellation_id, last_action_id=action_id)
            .returning(fact)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        await self._session.execute(
            insert(FinancialActionTransaction),
            [
                {
                    "user_id": self._user_id,
                    "action_id": action_id,
                    "transaction_id": record.id,
                    "before_state": before[record.id].model_dump(mode="json"),
                    "after_state": TransactionState.model_validate(
                        record, from_attributes=True
                    ).model_dump(mode="json"),
                }
                for record in updated
            ],
        )

    async def _record_change(
        self, fact: Transaction, before: TransactionState, *, action_id: UUID
    ) -> TransactionState:
        fact.last_action_id = action_id
        await self._session.flush()
        await self._session.refresh(fact, attribute_names=["revision"])
        after = TransactionState.model_validate(fact, from_attributes=True)
        self._session.add(
            FinancialActionTransaction(
                user_id=self._user_id,
                action_id=action_id,
                transaction_id=fact.id,
                before_state=before.model_dump(mode="json"),
                after_state=after.model_dump(mode="json"),
            )
        )
        await self._session.flush()
        return after

    def _active_transactions(
        self,
    ) -> Select[
        tuple[
            UUID,
            UUID,
            date,
            Decimal,
            str,
            str,
            UUID | None,
            str,
            UUID | None,
            int,
            UUID | None,
        ]
    ]:
        return (
            select(
                Transaction.id,
                Transaction.account_id,
                Transaction.occurred_on,
                Transaction.amount,
                Transaction.description,
                Transaction.kind,
                _effective_category_id,
                case(
                    (_inherits_category, "inherited"), else_=Transaction.category_origin
                ),
                case(
                    (~_inherits_category, Transaction.categorization_rule_id),
                    else_=None,
                ),
                Transaction.revision,
                Transaction.refund_of_transaction_id,
            )
            .outerjoin(
                _original,
                and_(
                    _original.user_id == Transaction.user_id,
                    _original.id == Transaction.refund_of_transaction_id,
                ),
            )
            .where(
                Transaction.user_id == self._user_id,
                Transaction.cancelled_by_id.is_(None),
            )
        )

    async def get_transaction(self, transaction_id: UUID) -> TransactionView | None:
        statement = self._active_transactions().where(Transaction.id == transaction_id)
        row = (await self._session.execute(statement)).tuples().one_or_none()
        return None if row is None else TransactionView(*row)

    async def list_transactions(
        self,
        *,
        filters: TransactionFilters = _NO_FILTERS,
        after: tuple[date, UUID] | None = None,
        limit: int = 50,
    ) -> TransactionPage:
        if not 1 <= limit <= 100:
            raise ValueError("Transaction page size must be from 1 to 100.")

        statement = (
            self._active_transactions()
            .order_by(Transaction.occurred_on.desc(), Transaction.id.desc())
            .limit(limit + 1)
        )
        if filters.start_date is not None:
            statement = statement.where(Transaction.occurred_on >= filters.start_date)
        if filters.end_date is not None:
            statement = statement.where(Transaction.occurred_on < filters.end_date)
        if filters.account_id is not None:
            statement = statement.where(Transaction.account_id == filters.account_id)
        if filters.category_id is not None:
            statement = statement.where(_effective_category_id == filters.category_id)
        if filters.kind is not None:
            statement = statement.where(Transaction.kind == filters.kind)
        if after is not None:
            statement = statement.where(
                tuple_(Transaction.occurred_on, Transaction.id) < after
            )

        rows = (await self._session.execute(statement)).tuples()
        items = [TransactionView(*row) for row in rows]
        if len(items) <= limit:
            return TransactionPage(items=items, next_position=None)

        items.pop()
        last = items[-1]
        return TransactionPage(items=items, next_position=(last.occurred_on, last.id))
