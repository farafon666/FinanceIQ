"""Validate complete source-account choices against real runtime-owned accounts."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.imports.mappings import (
    AccountMappingIssue,
    AccountMappingProblem,
    AccountMappingSelection,
    InvalidAccountMappings,
    validate_account_mappings,
)
from tests.support.financial import archive_account, book

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

OUTGOING = "Карта"
INCOMING = "карта "
EXPENSE = " Карта"


async def snapshot(connection: AsyncConnection) -> list[object]:
    rows = await connection.execute(
        text("""
        SELECT (SELECT jsonb_agg(a ORDER BY a.id) FROM accounts a),
               (SELECT jsonb_agg(b ORDER BY b.id) FROM import_batches b),
               (SELECT jsonb_agg(a ORDER BY a.id) FROM import_attempts a),
               (SELECT jsonb_agg(m ORDER BY m.id) FROM import_account_mappings m),
               (SELECT jsonb_agg(t ORDER BY t.id) FROM transactions t)
        """)
    )
    return list(rows.one())


async def test_whole_book_mapping_checks_exact_names_and_owner(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        own = await book(connection)
        archived = await book(connection, owner=own.owner)
        foreign = await book(connection)

    async with financial_engine.begin() as connection:
        await archive_account(connection, archived)
        assert (
            await connection.scalar(text("SELECT current_user")) == "financeiq_runtime"
        )
        before = await snapshot(connection)

    required = {OUTGOING, INCOMING, EXPENSE}
    outgoing = AccountMappingSelection(OUTGOING, own.account)
    incoming = AccountMappingSelection(INCOMING, own.account)
    expense = AccountMappingSelection(EXPENSE, own.account)
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        assert await validate_account_mappings(
            session,
            user_id=own.owner,
            required_source_names=required,
            selections=[outgoing, incoming, expense],
        ) == dict.fromkeys(required, own.account)

        async def rejected(
            selections: list[AccountMappingSelection],
        ) -> tuple[AccountMappingIssue, ...]:
            with pytest.raises(InvalidAccountMappings) as failure:
                await validate_account_mappings(
                    session,
                    user_id=own.owner,
                    required_source_names=required,
                    selections=selections,
                )
            return failure.value.issues

        assert await rejected([outgoing, expense]) == (
            AccountMappingIssue(INCOMING, AccountMappingProblem.REQUIRED),
        )
        assert await rejected([outgoing, incoming, expense, outgoing]) == (
            AccountMappingIssue(OUTGOING, AccountMappingProblem.DUPLICATE),
        )
        assert set(
            await rejected(
                [outgoing, incoming, AccountMappingSelection("КАРТА", own.account)]
            )
        ) == {
            AccountMappingIssue(EXPENSE, AccountMappingProblem.REQUIRED),
            AccountMappingIssue("КАРТА", AccountMappingProblem.UNKNOWN_SOURCE),
        }
        for unavailable in (foreign.account, uuid4(), archived.account):
            assert await rejected(
                [outgoing, AccountMappingSelection(INCOMING, unavailable), expense]
            ) == (AccountMappingIssue(INCOMING, AccountMappingProblem.UNAVAILABLE),)

    async with financial_engine.connect() as connection:
        assert await snapshot(connection) == before


async def test_mapping_preserves_unicode_without_normalization(
    financial_engine: AsyncEngine,
) -> None:
    async with financial_engine.begin() as connection:
        own = await book(connection)

    composed, decomposed = "Ё", "Е\u0308"
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        result: dict[str, UUID] = await validate_account_mappings(
            session,
            user_id=own.owner,
            required_source_names={composed, decomposed},
            selections=[
                AccountMappingSelection(composed, own.account),
                AccountMappingSelection(decomposed, own.account),
            ],
        )
    assert result == {composed: own.account, decomposed: own.account}
