"""Verify repeat lookup and matching with accepted history in PostgreSQL."""

import asyncio
from datetime import date
from decimal import Decimal
from hashlib import sha256
from time import monotonic
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.db.financial_actions import FinancialAction
from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.imports.mappings import (
    AccountMappingSelection,
    InvalidAccountMappings,
)
from financeiq.modules.imports.matching import (
    MatchingUnavailable,
    find_repeated_workbook,
    fingerprint_movement,
    match_staged_movements,
)
from financeiq.modules.imports.matching_repository import MovementKey
from financeiq.modules.imports.models import ImportAttempt
from financeiq.modules.imports.normalization import StagedMovement, StagedRow
from financeiq.modules.imports.staging_repository import insert_staged_rows
from financeiq.modules.imports.xlsx_supervisor import ParseFailure, ParseWorkerError
from tests.support.financial import Book, accept_book, book, cancel, linked_book

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]
DAY = date(2026, 10, 1)


async def staged_attempt(
    engine: AsyncEngine, original: Book, rows: list[StagedRow]
) -> UUID:
    batch_id, attempt_id = uuid4(), uuid4()
    async with create_session_factory(engine)() as session, transaction(session):
        await session.execute(
            text(
                "INSERT INTO import_batches(id,user_id,source_code,format_code,"
                "file_sha256,byte_size) VALUES "
                "(:batch,:owner,'money_manager','money_manager_xlsx_v1',:digest,100)"
            ),
            {
                "batch": batch_id,
                "owner": original.owner,
                "digest": sha256(batch_id.bytes).digest(),
            },
        )
        await session.execute(
            text(
                "INSERT INTO import_attempts(id,user_id,batch_id,attempt_number,"
                "received_at,expires_at,parser_version) VALUES "
                "(:attempt,:owner,:batch,1,statement_timestamp(),"
                "statement_timestamp()+interval '86400 seconds','test')"
            ),
            {"attempt": attempt_id, "owner": original.owner, "batch": batch_id},
        )
        attempt = await session.get_one(ImportAttempt, attempt_id)
        if rows:
            await insert_staged_rows(session, attempt, rows)
        attempt.excel_date_system = "1900"
        attempt.source_row_count = len(rows)
        attempt.movement_count = sum(len(row.movements) for row in rows)
    return attempt_id


def expense(number: int, amount: str = "-100.00", comment: str = "") -> StagedRow:
    return StagedRow(
        "Расходы",
        number,
        {"comment": comment},
        None,
        [],
        (StagedMovement("Наличные", "single", DAY, Decimal(amount), comment),),
    )


async def test_repeat_returns_saved_result_and_preserves_cancellation(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        original = await book(connection)
        other = await book(connection)
    digest = sha256(original.batch.bytes).digest()
    async with create_session_factory(financial_engine)() as session:
        async with transaction(session, read_only_snapshot=True):
            repeated = await find_repeated_workbook(
                session, user_id=original.owner, file_sha256=digest
            )
            assert repeated is not None
            assert repeated.batch_id == original.batch
            assert repeated.attempt is not None
            assert repeated.attempt.id == original.attempt
            assert repeated.attempt.status == "accepted"
            assert repeated.attempt.expired is False
            assert repeated.attempt.cancellation_id is None
            result = await session.scalar(
                select(FinancialAction.details["result"]).where(
                    FinancialAction.id == original.action
                )
            )
            assert repeated.attempt.accepted_result == result
            assert result is not None
            assert (
                await find_repeated_workbook(
                    session, user_id=other.owner, file_sha256=digest
                )
                is None
            )

        async with financial_engine.begin() as connection:
            cancellation_id = await cancel(connection, original)
            await book(
                connection,
                owner=original.owner,
                account=original.account,
                batch=original.batch,
                number=2,
                accept=False,
            )
        async with transaction(session, read_only_snapshot=True):
            repeated = await find_repeated_workbook(
                session, user_id=original.owner, file_sha256=digest
            )
            assert repeated is not None and repeated.attempt is not None
            assert repeated.attempt.id == original.attempt
            assert repeated.attempt.cancellation_id == cancellation_id
            assert repeated.attempt.accepted_result == result


async def test_repeat_of_unaccepted_book_reports_effective_expiry(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        original = await book(connection, accept=False)
    async with (
        create_session_factory(financial_engine)() as session,
        transaction(session),
    ):
        repeated = await find_repeated_workbook(
            session,
            user_id=original.owner,
            file_sha256=sha256(original.batch.bytes).digest(),
        )
        assert repeated is not None and repeated.attempt is not None
        assert repeated.batch_id == original.batch
        assert repeated.attempt.id == original.attempt
        assert repeated.attempt.status == "processing"
        assert repeated.attempt.expired is True
        assert repeated.attempt.accepted_result is None


async def test_matches_facts_once_and_preserves_every_movement(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        original = await book(connection, ("-100.00", "-100.00"), accept=False)
        key = MovementKey(original.account, DAY, Decimal("-100.00"))
        await connection.execute(
            text("UPDATE import_movements SET fingerprint=:digest WHERE id=:id"),
            {"digest": fingerprint_movement(key, ""), "id": original.movements[0]},
        )
        await accept_book(connection, original, ("-100.00", "-100.00"))
        extra_observation = await linked_book(connection, original)
        withdrawn = await linked_book(connection, original)
        await cancel(connection, withdrawn)
        excluded = await book(
            connection, owner=original.owner, account=original.account
        )
        await cancel(connection, excluded)
        await book(connection)
        await book(
            connection,
            owner=original.owner,
            account=original.account,
            occurred_on="2026-10-02",
        )
        await book(
            connection, ("100.00",), owner=original.owner, account=original.account
        )
    attempt = await staged_attempt(
        financial_engine,
        original,
        [
            expense(3),
            expense(4, comment="Поздняя запись"),
            expense(5, "-99.00"),
            expense(6, "-99.00"),
            expense(7, "-98.00"),
        ],
    )
    async with (
        create_session_factory(financial_engine)() as session,
        transaction(session, read_only_snapshot=True),
    ):
        result = await match_staged_movements(
            session,
            user_id=original.owner,
            attempt_id=attempt,
            selections=[AccountMappingSelection("Наличные", original.account)],
            deadline=monotonic() + 10,
        )
    groups = {group.key.amount: group for group in result.groups}
    existing = groups[Decimal("-100.00")]
    assert existing.proposal == "pending"
    assert [movement.row_number for movement in existing.movements] == [3, 4]
    assert existing.exact_candidate_ids_by_comment == {"": (original.facts[0],)}
    assert {fact.id for fact in existing.candidates} == set(original.facts)
    assert [fact.id for fact in existing.cancelled_facts] == list(excluded.facts)
    provenance = next(
        fact.observations
        for fact in existing.candidates
        if fact.id == original.facts[0]
    )
    assert {observation.attempt_id for observation in provenance} == {
        original.attempt,
        extra_observation.attempt,
        withdrawn.attempt,
    }
    assert {
        observation.attempt_id for observation in provenance if observation.cancelled
    } == {withdrawn.attempt}
    repeated = groups[Decimal("-99.00")]
    assert repeated.proposal == "pending"
    assert [movement.row_number for movement in repeated.movements] == [5, 6]
    assert repeated.candidates == ()
    assert groups[Decimal("-98.00")].proposal == "insert"


async def test_matching_requires_a_completed_owned_attempt_and_eligible_mapping(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        original = await book(connection, accept=False)
        other = await book(connection)
    attempt = await staged_attempt(financial_engine, original, [expense(3)])
    async with create_session_factory(financial_engine)() as session:
        with pytest.raises(MatchingUnavailable):
            async with transaction(session):
                await match_staged_movements(
                    session,
                    user_id=other.owner,
                    attempt_id=attempt,
                    selections=[],
                    deadline=monotonic() + 10,
                )
        with pytest.raises(MatchingUnavailable):
            async with transaction(session):
                await match_staged_movements(
                    session,
                    user_id=original.owner,
                    attempt_id=original.attempt,
                    selections=[],
                    deadline=monotonic() + 10,
                )
        with pytest.raises(InvalidAccountMappings):
            async with transaction(session):
                await match_staged_movements(
                    session,
                    user_id=original.owner,
                    attempt_id=attempt,
                    selections=[AccountMappingSelection("Наличные", other.account)],
                    deadline=monotonic() + 10,
                )


async def test_transfer_sides_match_only_on_their_own_accounts(
    financial_engine: AsyncEngine,
) -> None:
    incoming_account = uuid4()
    async with financial_engine.begin() as connection:
        original = await book(connection)
        await cancel(connection, original)
        await connection.execute(
            text(
                "INSERT INTO accounts(id,user_id,name,currency_code) "
                "VALUES (:id,:owner,'Transfer destination','RUB')"
            ),
            {"id": incoming_account, "owner": original.owner},
        )
        await book(
            connection, ("100.00",), owner=original.owner, account=original.account
        )
    attempt = await staged_attempt(
        financial_engine,
        original,
        [
            StagedRow(
                "Переводы",
                7,
                {},
                None,
                [],
                (
                    StagedMovement("Наличные", "outgoing", DAY, Decimal("-100"), ""),
                    StagedMovement("Карта", "incoming", DAY, Decimal("100"), ""),
                ),
            )
        ],
    )
    async with (
        create_session_factory(financial_engine)() as session,
        transaction(session, read_only_snapshot=True),
    ):
        result = await match_staged_movements(
            session,
            user_id=original.owner,
            attempt_id=attempt,
            selections=[
                AccountMappingSelection("Наличные", original.account),
                AccountMappingSelection("Карта", incoming_account),
            ],
            deadline=monotonic() + 10,
        )
    groups = {group.movements[0].side: group for group in result.groups}
    assert groups["outgoing"].proposal == "pending"
    assert groups["outgoing"].candidates == ()
    assert [fact.id for fact in groups["outgoing"].cancelled_facts] == list(
        original.facts
    )
    assert groups["incoming"].proposal == "insert"
    assert groups["incoming"].key.account_id == incoming_account


@pytest.mark.parametrize("interrupt", ["deadline", "cancel"])
async def test_matching_stops_during_a_database_wait(
    financial_engine: AsyncEngine, financial_migrator: AsyncEngine, interrupt: str
) -> None:
    async with financial_engine.begin() as connection:
        original = await book(connection, accept=False)
    attempt = await staged_attempt(financial_engine, original, [expense(3)])
    async with financial_migrator.begin() as blocker:
        await blocker.execute(
            text("LOCK TABLE import_movements IN ACCESS EXCLUSIVE MODE")
        )

        async def match() -> None:
            async with (
                create_session_factory(financial_engine)() as session,
                transaction(session),
            ):
                await match_staged_movements(
                    session,
                    user_id=original.owner,
                    attempt_id=attempt,
                    selections=[AccountMappingSelection("Наличные", original.account)],
                    deadline=monotonic() + (0.25 if interrupt == "deadline" else 10),
                )

        task = asyncio.create_task(match())
        if interrupt == "deadline":
            with pytest.raises(ParseWorkerError) as caught:
                await asyncio.wait_for(task, 5)
            assert caught.value.reason == ParseFailure.TIMEOUT
        else:
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
