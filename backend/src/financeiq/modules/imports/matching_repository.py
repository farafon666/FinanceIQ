"""Read owner-scoped import identity and the source of matching financial facts."""

from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer

from financeiq.db.financial_actions import FinancialAction
from financeiq.modules.imports.models import (
    ImportAccountMapping,
    ImportAttempt,
    ImportBatch,
    ImportCancellation,
    ImportMovement,
    ImportRow,
)
from financeiq.modules.transactions.models import Transaction

SOURCE_CODE = "money_manager"


@dataclass(frozen=True, slots=True)
class RepeatedAttempt:
    id: UUID
    status: str
    expires_at: datetime
    expired: bool
    cancellation_id: UUID | None
    accepted_result: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class RepeatedWorkbook:
    batch_id: UUID
    attempt: RepeatedAttempt | None


async def find_repeated_workbook(
    session: AsyncSession, *, user_id: UUID, file_sha256: bytes
) -> RepeatedWorkbook | None:
    """Prefer a saved acceptance, including a cancelled one, to a working attempt."""
    batch = ImportBatch
    attempt = ImportAttempt
    cancellation = ImportCancellation
    saved = aliased(attempt)
    preferred_attempt_id = (
        select(saved.id)
        .where(saved.user_id == batch.user_id, saved.batch_id == batch.id)
        .order_by((saved.status == "accepted").desc(), saved.attempt_number.desc())
        .limit(1)
        .correlate(batch)
        .scalar_subquery()
    )
    statement = (
        select(
            batch.id,
            attempt,
            cancellation.id,
            FinancialAction.details["result"],
            func.statement_timestamp(),
        )
        .select_from(batch)
        .outerjoin(
            attempt,
            and_(attempt.user_id == batch.user_id, attempt.id == preferred_attempt_id),
        )
        .outerjoin(
            cancellation,
            and_(
                cancellation.user_id == attempt.user_id,
                cancellation.attempt_id == attempt.id,
            ),
        )
        .outerjoin(
            FinancialAction,
            and_(
                FinancialAction.user_id == attempt.user_id,
                FinancialAction.id == attempt.accepted_action_id,
            ),
        )
        .where(
            batch.user_id == user_id,
            batch.source_code == SOURCE_CODE,
            batch.file_sha256 == file_sha256,
        )
        .options(defer(attempt.preview_plan))
    )
    row = (await session.execute(statement)).tuples().one_or_none()
    if row is None:
        return None
    batch_id, existing, cancellation_id, result, checked_at = row
    if existing is None:
        return RepeatedWorkbook(batch_id, None)
    return RepeatedWorkbook(
        batch_id,
        RepeatedAttempt(
            existing.id,
            existing.status,
            existing.expires_at,
            existing.status != "accepted" and existing.expires_at <= checked_at,
            cancellation_id,
            result,
        ),
    )


class MatchingUnavailable(LookupError):
    def __init__(self) -> None:
        super().__init__("Import attempt is unavailable for matching.")


@dataclass(frozen=True, order=True, slots=True)
class MovementKey:
    """Search key in the owner's scope. The Money Manager profile is RUB-only."""

    account_id: UUID
    occurred_on: date
    amount: Decimal


async def read_active_match_facts(
    session: AsyncSession, user_id: UUID, fact_ids: Sequence[UUID]
) -> dict[UUID, tuple[MovementKey, int]]:
    fact = Transaction
    rows = await session.execute(
        select(
            fact.id, fact.account_id, fact.occurred_on, fact.amount, fact.revision
        ).where(
            fact.user_id == user_id,
            fact.id.in_(fact_ids),
            fact.cancelled_by_id.is_(None),
        )
    )
    return {
        identity: (MovementKey(account_id, day, amount), revision)
        for identity, account_id, day, amount, revision in rows.tuples()
    }


@dataclass(frozen=True, slots=True)
class MatchingMovement:
    id: UUID
    mapping_id: UUID
    source_account_name: str
    sheet_name: str
    row_number: int
    side: str
    occurred_on: date
    amount: Decimal
    source_comment: str


@dataclass(frozen=True, slots=True)
class SourceObservation:
    id: UUID
    attempt_id: UUID
    sheet_name: str
    row_number: int
    side: str
    source_account_name: str
    excel_date_system: str | None
    source_values: dict[str, object] | None
    source_comment: str
    fingerprint_version: str
    fingerprint: bytes | None
    cancelled: bool


@dataclass(frozen=True, slots=True)
class HistoricalMatch:
    key: MovementKey
    fact_id: UUID
    revision: int
    cancellation_id: UUID | None
    observation: SourceObservation


async def load_matching_movements(
    session: AsyncSession, *, user_id: UUID, attempt_id: UUID
) -> list[MatchingMovement]:
    attempt = ImportAttempt
    movement = ImportMovement
    row = ImportRow
    mapping = ImportAccountMapping
    count = await session.scalar(
        select(attempt.movement_count).where(
            attempt.user_id == user_id,
            attempt.id == attempt_id,
            attempt.status.in_(("processing", "preview")),
            attempt.content_present,
            attempt.source_row_count.is_not(None),
            attempt.excel_date_system.is_not(None),
            attempt.expires_at > func.clock_timestamp(),
        )
    )
    if count is None:
        raise MatchingUnavailable()
    # Read each staging table once. Fresh attempts can have thousands of children
    # before PostgreSQL has statistics for their owner and attempt IDs.
    coordinates = {
        row_id: (sheet, number)
        for row_id, sheet, number in (
            await session.execute(
                select(row.id, row.sheet_name, row.row_number).where(
                    row.user_id == user_id, row.attempt_id == attempt_id
                )
            )
        ).tuples()
    }
    source_names = {
        mapping_id: name
        for mapping_id, name in (
            await session.execute(
                select(mapping.id, mapping.source_account_name).where(
                    mapping.user_id == user_id, mapping.attempt_id == attempt_id
                )
            )
        ).tuples()
    }
    statement = select(
        movement.id,
        movement.mapping_id,
        movement.row_id,
        movement.side,
        movement.occurred_on,
        movement.amount,
        movement.source_comment,
    ).where(
        movement.user_id == user_id,
        movement.attempt_id == attempt_id,
    )
    rows = (await session.execute(statement)).tuples().all()
    if len(rows) != count:
        raise MatchingUnavailable()
    movements = []
    for identity, mapping_id, row_id, side, day, amount, comment in rows:
        if day is None or amount is None or comment is None:
            raise MatchingUnavailable()
        sheet, number = coordinates[row_id]
        movements.append(
            MatchingMovement(
                identity,
                mapping_id,
                source_names[mapping_id],
                sheet,
                number,
                side,
                day,
                amount,
                comment,
            )
        )
    return sorted(
        movements, key=lambda value: (value.sheet_name, value.row_number, value.side)
    )


async def stream_historical_matches(
    session: AsyncSession, *, user_id: UUID, keys: Sequence[MovementKey]
) -> AsyncGenerator[HistoricalMatch]:
    fact = Transaction
    movement = ImportMovement
    attempt = ImportAttempt
    batch = ImportBatch
    row = ImportRow
    mapping = ImportAccountMapping
    cancellation = ImportCancellation

    facts_for_keys = select(
        fact.id,
        fact.user_id,
        fact.account_id,
        fact.occurred_on,
        fact.amount,
        fact.revision,
        fact.cancelled_by_id,
    ).where(
        fact.user_id == user_id,
        tuple_(fact.account_id, fact.occurred_on, fact.amount).in_(
            [(key.account_id, key.occurred_on, key.amount) for key in keys]
        ),
    )
    # Keep the active lookup eligible for its partial index.
    facts = aliased(
        fact,
        facts_for_keys.where(fact.cancelled_by_id.is_(None))
        .union_all(facts_for_keys.where(fact.cancelled_by_id.is_not(None)))
        .subquery(),
    )
    statement = (
        select(
            facts.id,
            facts.account_id,
            facts.occurred_on,
            facts.amount,
            facts.revision,
            facts.cancelled_by_id,
            movement.id,
            movement.attempt_id,
            row.sheet_name,
            row.row_number,
            movement.side,
            mapping.source_account_name,
            attempt.excel_date_system,
            row.source_values,
            movement.source_comment,
            movement.fingerprint_version,
            movement.fingerprint,
            cancellation.id.is_not(None),
        )
        .select_from(facts)
        .join(
            movement,
            and_(
                movement.user_id == facts.user_id,
                movement.result_transaction_id == facts.id,
                movement.account_id == facts.account_id,
                movement.occurred_on == facts.occurred_on,
                movement.amount == facts.amount,
            ),
        )
        .join(
            attempt,
            and_(
                attempt.user_id == movement.user_id,
                attempt.id == movement.attempt_id,
                attempt.status == "accepted",
            ),
        )
        .join(
            batch,
            and_(
                batch.user_id == attempt.user_id,
                batch.id == attempt.batch_id,
                batch.source_code == SOURCE_CODE,
            ),
        )
        .join(
            row,
            and_(
                row.user_id == movement.user_id,
                row.attempt_id == movement.attempt_id,
                row.id == movement.row_id,
            ),
        )
        .join(
            mapping,
            and_(
                mapping.user_id == movement.user_id,
                mapping.attempt_id == movement.attempt_id,
                mapping.id == movement.mapping_id,
            ),
        )
        .outerjoin(
            cancellation,
            and_(
                cancellation.user_id == attempt.user_id,
                cancellation.attempt_id == attempt.id,
            ),
        )
        .execution_options(yield_per=256)
    )
    results = await session.stream(statement)
    try:
        async for record in results.tuples():
            (
                fact_id,
                account_id,
                day,
                amount,
                revision,
                cancellation_id,
                identity,
                attempt_id,
                sheet,
                number,
                side,
                source_account,
                date_system,
                source_values,
                comment,
                version,
                fingerprint,
                cancelled,
            ) = record
            if comment is None:
                raise MatchingUnavailable()
            yield HistoricalMatch(
                MovementKey(account_id, day, amount),
                fact_id,
                revision,
                cancellation_id,
                SourceObservation(
                    identity,
                    attempt_id,
                    sheet,
                    number,
                    side,
                    source_account,
                    date_system,
                    source_values,
                    comment,
                    version,
                    fingerprint,
                    cancelled,
                ),
            )
    finally:
        await results.close()
