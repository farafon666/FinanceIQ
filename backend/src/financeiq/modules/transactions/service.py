"""Read the current owner's facts and record new ones during import."""

from collections.abc import Sequence
from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import transaction
from financeiq.modules.accounts.queries import active_rub_account_ids
from financeiq.modules.imports.queries import ImportInsert, get_import_inserts
from financeiq.modules.transactions.contracts import (
    InvalidImportedFact,
    NewImportedFact,
)
from financeiq.modules.transactions.domain import validate_imported_facts
from financeiq.modules.transactions.repository import (
    TransactionFilters,
    TransactionPage,
    TransactionRepository,
    TransactionView,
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
