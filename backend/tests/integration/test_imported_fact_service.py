"""Use the Transactions write service inside a synthetic book acceptance."""

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from financeiq.db.errors import DatabaseError
from financeiq.db.locks import lock_financial_owner, lock_financial_rows
from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.transactions.contracts import (
    InvalidImportedFact,
    NewImportedFact,
)
from financeiq.modules.transactions.service import create_imported_facts
from financeiq.shared.financial_evidence import TransactionState
from tests.integration.test_transaction_api import AUTH, TRANSACTIONS
from tests.integration.test_transaction_api import (
    transaction_clients as transaction_clients,
)
from tests.support.financial import Book, action, archive_account, book, confirmation

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

DAY = date(2024, 10, 1)


def new_facts(value: Book, amounts: tuple[str, ...]) -> tuple[NewImportedFact, ...]:
    return tuple(
        NewImportedFact(
            id=fact,
            source_movement_id=movement,
            account_id=value.account,
            occurred_on=DAY,
            amount=Decimal(amount),
            description="  Кафе Ё  " if index == 0 else "",
            kind="unclassified",
        )
        for index, (fact, movement, amount) in enumerate(
            zip(value.facts, value.movements, amounts, strict=True)
        )
    )


async def prepare_acceptance(
    session: AsyncSession,
    value: Book,
    facts: tuple[NewImportedFact, ...],
    *,
    source_row_count: int | None = None,
    wrong_final_state: bool = False,
) -> None:
    if source_row_count is None:
        source_row_count = len(facts)
    await lock_financial_owner(session, value.owner)
    await lock_financial_rows(
        session,
        value.owner,
        account_ids={fact.account_id for fact in facts},
        batch_ids=[value.batch],
        attempt_ids=[value.attempt],
    )
    movements = [
        {
            "movement_id": str(fact.source_movement_id),
            "transaction_id": str(fact.id),
            "decision": "insert",
        }
        for fact in facts
    ]
    states = [
        {
            "transaction_id": str(fact.id),
            "state": TransactionState(
                kind="income" if wrong_final_state else fact.kind,
                category_id=None,
                category_origin="none",
                categorization_rule_id=None,
                refund_of_transaction_id=None,
                refund_action_id=None,
                last_action_id=value.action,
                revision=1,
                cancelled_by_id=None,
            ).model_dump(mode="json"),
        }
        for fact in facts
    ]
    _, details = await action(
        await session.connection(),
        value.owner,
        "import_confirm",
        identity=value.action,
        attempt=value.attempt,
        parameters={
            "parse_complete": True,
            "errors": [],
            "pending": [],
            "movements": movements,
        },
        result={
            "movements": movements,
            "source_row_count": source_row_count,
            "movement_count": len(facts),
            "transaction_ids": [str(fact.id) for fact in facts],
            "classifications": states,
            "facts": [
                {
                    "transaction_id": str(fact.id),
                    "account_id": str(fact.account_id),
                    "occurred_on": fact.occurred_on.isoformat(),
                }
                for fact in facts
            ],
        },
    )
    await session.execute(
        text(
            "UPDATE import_attempts SET status='preview',excel_date_system='1900',"
            "preview_digest=:digest,preview_plan=CAST(:plan AS jsonb),"
            "source_row_count=:rows,movement_count=:count WHERE id=:attempt"
        ),
        {
            "attempt": value.attempt,
            "digest": b"e" * 32,
            "plan": json.dumps(details["accepted_plan"]),
            "rows": source_row_count,
            "count": len(facts),
        },
    )
    await session.execute(
        text(
            "UPDATE import_movements SET decision='insert',result_transaction_id=:fact,"
            "source_comment=:description WHERE id=:movement"
        ),
        [
            {
                "movement": fact.source_movement_id,
                "fact": fact.id,
                "description": fact.description,
            }
            for fact in facts
        ],
    )


async def accept(session: AsyncSession, value: Book) -> None:
    await session.execute(
        text(
            "UPDATE import_attempts SET status='accepted',accepted_action_id=:action,"
            "preview_plan=NULL WHERE id=:attempt"
        ),
        {"attempt": value.attempt, "action": value.action},
    )


async def test_committed_facts_preserve_provenance_audit_and_api_fields(
    financial_engine: AsyncEngine,
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    amounts = ("12.30", "-12.30", "-12.30")
    anchor_day = DAY - timedelta(days=1)
    async with financial_engine.begin() as connection:
        value = await book(
            connection, amounts, owner=owner, accept=False, occurred_on=DAY.isoformat()
        )
        history = await confirmation(
            connection, value, start=DAY.isoformat(), end=DAY.isoformat()
        )
        overlapping_history = await confirmation(
            connection, value, start=anchor_day.isoformat(), end=DAY.isoformat()
        )
        balance = await confirmation(
            connection, value, start=anchor_day.isoformat(), balance=True
        )

    account_path = f"/api/v1/accounts/{value.account}"
    balance_path = f"{account_path}/balance/{DAY}"
    response = await client.get(balance_path)
    assert response.status_code == 200, response.text
    estimated = response.json()
    assert estimated["status"] == "estimated"
    assert estimated["balance"] == "0.00"
    assert estimated["anchor"] == {
        "confirmation_id": str(balance),
        "balance_date": anchor_day.isoformat(),
    }

    first, second, third = new_facts(value, amounts)
    facts = (replace(first, amount=Decimal("12.300"), kind="income"), second, third)
    factory = create_session_factory(financial_engine)
    async with factory() as session, transaction(session):
        await prepare_acceptance(session, value, facts)
        assert (
            await create_imported_facts(
                session,
                user_id=owner,
                attempt_id=value.attempt,
                action_id=value.action,
                facts=facts,
            )
            == value.facts
        )
        await accept(session, value)
    async with financial_engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT t.source_movement_id,m.result_transaction_id,t.revision,t.category_origin,"
                "i.before_state,i.after_state FROM transactions t JOIN import_movements m "
                "ON m.id=t.source_movement_id JOIN financial_action_transactions i "
                "ON i.transaction_id=t.id AND i.action_id=t.last_action_id WHERE t.user_id=:owner"
            ),
            {"owner": owner},
        )
        actual = {row.result_transaction_id: row for row in rows}
        assert set(actual) == set(value.facts)
        for fact in facts:
            row = actual[fact.id]
            assert row.source_movement_id == fact.source_movement_id
            assert row.revision == 1 and row.category_origin == "none"
            assert row.before_state == {}
            assert row.after_state["kind"] == fact.kind
        assert await connection.scalar(
            text("SELECT facts_version FROM accounts WHERE id=:id"),
            {"id": value.account},
        ) == len(facts)
        revocations = await connection.execute(
            text(
                "SELECT id, revocation_action_id FROM history_confirmations "
                "WHERE account_id=:account"
            ),
            {"account": value.account},
        )
        assert dict(revocations.tuples().all()) == {
            history: value.action,
            overlapping_history: value.action,
        }

    for confirmation_id in (history, overlapping_history):
        response = await client.get(
            f"{account_path}/history-confirmations/{confirmation_id}"
        )
        assert response.status_code == 200, response.text
        assert response.json()["revocation_reason"] == "facts_added"

    response = await client.get(balance_path)
    assert response.status_code == 200, response.text
    assert response.json() == estimated | {
        "status": "unknown",
        "balance": None,
        "reason": "incomplete_history",
    }

    response = await client.get(f"{account_path}/balance/{anchor_day}")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "confirmed"
    assert response.json()["balance"] == estimated["balance"]
    assert response.json()["anchor"] == estimated["anchor"]

    response = await client.get(TRANSACTIONS)
    assert response.status_code == 200
    assert {row["id"]: row for row in response.json()["items"]} == {
        str(fact.id): {
            "id": str(fact.id),
            "account_id": str(value.account),
            "occurred_on": DAY.isoformat(),
            "amount": format(fact.amount, ".2f"),
            "description": fact.description,
            "kind": fact.kind,
            "category_id": None,
            "category_origin": "none",
            "categorization_rule_id": None,
            "revision": 1,
            "refund_of_transaction_id": None,
            "refund_warning": None,
        }
        for fact in facts
    }
    assert (await other.get(f"{TRANSACTIONS}/{first.id}")).status_code == 404
    paths = (await client.get("/api/v1/openapi.json")).json()["paths"]
    assert set(paths[TRANSACTIONS]) == {"get"}
    assert set(paths[f"{TRANSACTIONS}/{{transaction_id}}"]) == {"get"}


async def test_import_mixed_transfer_debit_requires_unclassified(
    financial_engine: AsyncEngine,
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    amounts = ("-1010.00", "1000.00")
    fee_amounts = ("-10.00",)
    async with financial_engine.begin() as connection:
        value = await book(
            connection,
            amounts,
            owner=owner,
            accept=False,
            occurred_on=DAY.isoformat(),
            transfer_row=True,
        )
        incoming_account = await connection.scalar(
            text("SELECT account_id FROM import_movements WHERE id=:id"),
            {"id": value.movements[1]},
        )
        assert isinstance(incoming_account, UUID)
        history = await confirmation(
            connection, value, start=DAY.isoformat(), end=DAY.isoformat()
        )
        fee = await book(
            connection,
            fee_amounts,
            owner=owner,
            account=value.account,
            accept=False,
            occurred_on=DAY.isoformat(),
        )

    debit, credit = new_facts(value, amounts)
    credit = replace(credit, account_id=incoming_account)
    factory = create_session_factory(financial_engine)
    with pytest.raises(InvalidImportedFact, match="mixed transfer debit"):
        async with factory() as session, transaction(session):
            rejected = (replace(debit, kind="expense"), credit)
            await prepare_acceptance(session, value, rejected, source_row_count=1)
            await create_imported_facts(
                session,
                user_id=owner,
                attempt_id=value.attempt,
                action_id=value.action,
                facts=rejected,
            )
            await accept(session, value)

    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 0
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM financial_actions WHERE id=:id"),
                {"id": value.action},
            )
            == 0
        )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM financial_action_transactions")
            )
            == 0
        )
        versions = await connection.scalars(
            text(
                "SELECT facts_version FROM accounts WHERE id IN (:outgoing,:incoming)"
            ),
            {"outgoing": value.account, "incoming": incoming_account},
        )
        assert versions.all() == [0, 0]
        assert (
            await connection.scalar(
                text(
                    "SELECT revocation_action_id FROM history_confirmations WHERE id=:id"
                ),
                {"id": history},
            )
            is None
        )

    (fee_fact,) = new_facts(fee, fee_amounts)
    for prepared_book, facts in (
        (value, (debit, credit)),
        (fee, (replace(fee_fact, kind="expense"),)),
    ):
        async with factory() as session, transaction(session):
            await prepare_acceptance(session, prepared_book, facts, source_row_count=1)
            assert (
                await create_imported_facts(
                    session,
                    user_id=owner,
                    attempt_id=prepared_book.attempt,
                    action_id=prepared_book.action,
                    facts=facts,
                )
                == prepared_book.facts
            )
            await accept(session, prepared_book)

    async with financial_engine.connect() as connection:
        row = (
            await connection.execute(
                text(
                    "SELECT t.amount,t.kind,a.after_state->>'kind' "
                    "FROM transactions t JOIN financial_action_transactions a "
                    "ON a.transaction_id=t.id AND a.action_id=t.last_action_id "
                    "WHERE t.id=:id"
                ),
                {"id": debit.id},
            )
        ).one()
        assert row == (Decimal("-1010.00"), "unclassified", "unclassified")

    response = await client.get(TRANSACTIONS, params={"kind": "expense"})
    assert response.status_code == 200
    assert [(item["id"], item["amount"]) for item in response.json()["items"]] == [
        (str(fee_fact.id), "-10.00")
    ]


@pytest.mark.parametrize(
    "invalid",
    [
        "foreign_account",
        "missing_account",
        "archived_account",
        "foreign_owner",
        "other_attempt",
        "different_amount",
        "wrong_result_id",
        "repeated_movement",
        "invalid_action",
        "link_decision",
    ],
)
async def test_rejects_mismatched_import_command(
    financial_engine: AsyncEngine, invalid: str
) -> None:
    amounts = ("-12.30",)
    async with financial_engine.begin() as connection:
        value = await book(
            connection, amounts, accept=False, occurred_on=DAY.isoformat()
        )
        other = await book(connection, accept=False)
        another_attempt = await book(
            connection, owner=value.owner, account=value.account, accept=False
        )
        if invalid == "archived_account":
            await archive_account(connection, value)
    (fact,) = new_facts(value, amounts)
    factory = create_session_factory(financial_engine)
    expected_error = (
        DatabaseError if invalid == "invalid_action" else InvalidImportedFact
    )
    with pytest.raises(expected_error):
        async with factory() as session, transaction(session):
            await prepare_acceptance(session, value, (fact,))
            if invalid == "link_decision":
                await session.execute(
                    text("UPDATE import_movements SET decision='link' WHERE id=:id"),
                    {"id": fact.source_movement_id},
                )
            changes = {
                "foreign_account": replace(fact, account_id=other.account),
                "missing_account": replace(fact, account_id=uuid4()),
                "other_attempt": replace(
                    fact, source_movement_id=another_attempt.movements[0]
                ),
                "different_amount": replace(fact, amount=Decimal("-13.30")),
                "wrong_result_id": replace(fact, id=uuid4()),
            }
            await create_imported_facts(
                session,
                user_id=other.owner if invalid == "foreign_owner" else value.owner,
                attempt_id=value.attempt,
                action_id=uuid4() if invalid == "invalid_action" else value.action,
                facts=(fact, replace(fact, id=uuid4()))
                if invalid == "repeated_movement"
                else (changes.get(invalid, fact),),
            )
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 0


async def test_failed_acceptance_rolls_back_facts_audit_and_account_effects(
    financial_engine: AsyncEngine,
) -> None:
    amounts = ("-12.30", "1.00")
    async with financial_engine.begin() as connection:
        value = await book(
            connection, amounts, accept=False, occurred_on=DAY.isoformat()
        )
        history = await confirmation(
            connection, value, start=DAY.isoformat(), end=DAY.isoformat()
        )
    facts = new_facts(value, amounts)
    factory = create_session_factory(financial_engine)
    with pytest.raises(DatabaseError):
        async with factory() as session, transaction(session):
            await prepare_acceptance(session, value, facts, wrong_final_state=True)
            await create_imported_facts(
                session,
                user_id=value.owner,
                attempt_id=value.attempt,
                action_id=value.action,
                facts=facts,
            )
            assert (
                await session.scalar(
                    text(
                        "SELECT revocation_action_id FROM history_confirmations WHERE id=:id"
                    ),
                    {"id": history},
                )
                == value.action
            )
            await accept(session, value)
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 0
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM financial_action_transactions")
            )
            == 0
        )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM financial_actions WHERE id=:id"),
                {"id": value.action},
            )
            == 0
        )
        assert (
            await connection.scalar(
                text("SELECT facts_version FROM accounts WHERE id=:id"),
                {"id": value.account},
            )
            == 0
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT revocation_action_id FROM history_confirmations WHERE id=:id"
                ),
                {"id": history},
            )
            is None
        )
        assert (
            await connection.scalar(
                text("SELECT status FROM import_attempts WHERE id=:id"),
                {"id": value.attempt},
            )
            == "processing"
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM import_movements WHERE result_transaction_id IS NOT NULL"
                )
            )
            == 0
        )
