"""Exercise transaction reads with real sessions and PostgreSQL runtime grants."""

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from financeiq.db.errors import DatabaseError
from financeiq.db.financial_actions import FinancialActionTransaction
from financeiq.db.session import create_session_factory
from financeiq.main import create_app
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from financeiq.modules.transactions.contracts import TransferSide
from financeiq.modules.transactions.models import Transaction
from financeiq.modules.transactions.repository import TransactionRepository
from financeiq.modules.transactions.service import (
    confirm_transfer as confirm_transfer_in_session,
)
from financeiq.modules.transactions.service import (
    set_transaction_category,
    set_transaction_kind,
)
from financeiq.shared.financial_evidence import TransactionState
from tests.support.financial import (
    archive_account,
    book,
    cancel,
    classify,
    confirm_transfers_in_one_action,
    confirmation,
    refund_parameters,
    snapshot,
    transfer,
)
from tests.support.postgres import TestPostgres

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

AUTH = "/api/v1/auth"
TRANSACTIONS = "/api/v1/transactions"
CATEGORIES = "/api/v1/categories"
ORIGIN = "https://test"


def write_headers(client: httpx.AsyncClient) -> dict[str, str]:
    return {"Origin": ORIGIN, CSRF_HEADER: client.cookies[CSRF_COOKIE]}


async def create_category(client: httpx.AsyncClient, kind: str) -> str:
    response = await client.post(
        CATEGORIES,
        json={"kind": kind, "name": f"Synthetic {uuid4()}"},
        headers=write_headers(client),
    )
    assert response.status_code == 201
    category_id: str = response.json()["id"]
    return category_id


async def change_category(
    client: httpx.AsyncClient,
    transaction_id: UUID,
    category_id: str | None,
    revision: int,
    request_id: UUID | None = None,
) -> httpx.Response:
    return await client.patch(
        f"{TRANSACTIONS}/{transaction_id}/category",
        headers=write_headers(client),
        json={
            "category_id": category_id,
            "expected_revision": revision,
            "request_id": str(request_id or uuid4()),
        },
    )


async def change_kind(
    client: httpx.AsyncClient,
    transaction_id: UUID,
    kind: str,
    revision: int,
    request_id: UUID | None = None,
    *,
    clear_category: bool = False,
) -> httpx.Response:
    return await client.patch(
        f"{TRANSACTIONS}/{transaction_id}/kind",
        headers=write_headers(client),
        json={
            "kind": kind,
            "expected_revision": revision,
            "request_id": str(request_id or uuid4()),
            "clear_category": clear_category,
        },
    )


async def confirm_transfer(
    client: httpx.AsyncClient,
    transaction_id: UUID,
    revision: int = 1,
    *,
    request_id: UUID | None = None,
    counterpart: tuple[UUID, int] | None = None,
    clear_categories: bool = False,
) -> httpx.Response:
    payload: dict[str, object] = {
        "request_id": str(request_id or uuid4()),
        "expected_revision": revision,
        "own_accounts": True,
        "clear_categories": clear_categories,
    }
    if counterpart is not None:
        payload["counterpart"] = {
            "transaction_id": str(counterpart[0]),
            "expected_revision": counterpart[1],
        }
    return await client.post(
        f"{TRANSACTIONS}/{transaction_id}/confirm-transfer",
        headers=write_headers(client),
        json=payload,
    )


def transfer_change_url(transaction_id: UUID) -> str:
    return f"{TRANSACTIONS}/{transaction_id}/transfer-change"


async def preview_transfer_change(
    client: httpx.AsyncClient, transaction_id: UUID, counterpart_id: UUID | None = None
) -> httpx.Response:
    payload = (
        {"operation": "unlink"}
        if counterpart_id is None
        else {"operation": "replace", "counterpart_transaction_id": str(counterpart_id)}
    )
    return await client.post(
        transfer_change_url(transaction_id) + "/preview",
        headers=write_headers(client),
        json=payload,
    )


def transfer_change_command(
    preview: httpx.Response, counterpart_id: UUID | None = None
) -> dict[str, object]:
    assert preview.status_code == 200, preview.json()
    payload: dict[str, object] = {
        "operation": "unlink",
        "request_id": str(uuid4()),
        "preview_digest": preview.json()["preview_digest"],
    }
    if counterpart_id is not None:
        payload.update(
            operation="replace",
            counterpart_transaction_id=str(counterpart_id),
            own_accounts=True,
        )
    return payload


async def change_transfer(
    client: httpx.AsyncClient, transaction_id: UUID, payload: dict[str, object]
) -> httpx.Response:
    return await client.post(
        transfer_change_url(transaction_id), headers=write_headers(client), json=payload
    )


@pytest_asyncio.fixture
async def transaction_clients(
    runtime_postgres: TestPostgres,
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[httpx.AsyncClient, httpx.AsyncClient]]:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "test")
    monkeypatch.setenv("FINANCEIQ_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv(
        "FINANCEIQ_DATABASE_URL",
        runtime_postgres.url("financeiq_runtime", sqlalchemy=True),
    )
    monkeypatch.setenv("FINANCEIQ_AUTH_RATE_LIMIT_SECRET", "ab" * 32)
    monkeypatch.delenv("FINANCEIQ_AUTH_TRUSTED_PROXIES", raising=False)
    app = create_app()
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 12345))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as first,
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as other,
    ):
        for label, client in (("first", first), ("other", other)):
            credentials = {
                "email": f"{label}@example.org",
                "password": "Synthetic transaction test password",
            }
            response = await client.post(
                f"{AUTH}/register",
                json=credentials | {"timezone": "Europe/Saratov"},
                headers={"Origin": ORIGIN},
            )
            assert response.status_code == 201, response.json()
            response = await client.post(
                f"{AUTH}/login", json=credentials, headers={"Origin": ORIGIN}
            )
            assert response.status_code == 204
        yield first, other


async def test_transaction_list_and_detail_are_scoped(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    other_owner = UUID((await other.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        own = await book(connection, ("-9999999999999999.99",), owner=owner)
        foreign = await book(connection, owner=other_owner)
        cancelled = await book(connection, owner=owner, occurred_on="2026-10-02")
    async with financial_engine.begin() as connection:
        await archive_account(connection, own)
        await cancel(connection, cancelled)

    response = await client.get(TRANSACTIONS, params={"account_id": str(own.account)})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    expected = {
        "id": str(own.facts[0]),
        "account_id": str(own.account),
        "occurred_on": "2026-10-01",
        "amount": "-9999999999999999.99",
        "description": "",
        "kind": "expense",
        "category_id": None,
        "category_origin": "none",
        "categorization_rule_id": None,
        "revision": 1,
        "refund_of_transaction_id": None,
        "refund_warning": None,
    }
    assert response.json() == {"items": [expected], "next_cursor": None}
    assert (await client.get(TRANSACTIONS)).json() == response.json()
    detail = await client.get(f"{TRANSACTIONS}/{own.facts[0]}")
    assert detail.status_code == 200
    assert detail.headers["cache-control"] == "no-store"
    assert detail.json() == expected

    other_category = (await other.get(CATEGORIES)).json()["items"][0]["id"]
    for params in (
        {"account_id": str(foreign.account)},
        {"account_id": str(uuid4())},
        {"category_id": other_category},
        {"category_id": str(uuid4())},
    ):
        response = await client.get(TRANSACTIONS, params=params)
        assert response.status_code == 200
        assert response.json() == {"items": [], "next_cursor": None}

    missing = await client.get(f"{TRANSACTIONS}/{uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    for identity in (cancelled.facts[0], foreign.facts[0]):
        response = await client.get(f"{TRANSACTIONS}/{identity}")
        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == missing.json()
    assert (await other.get(f"{TRANSACTIONS}/{own.facts[0]}")).json() == missing.json()


async def test_transaction_filters_use_the_refunds_effective_category(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    headers = {"Origin": ORIGIN, CSRF_HEADER: client.cookies[CSRF_COOKIE]}
    created = await client.post(
        CATEGORIES,
        json={"kind": "expense", "name": "Synthetic refund category"},
        headers=headers,
    )
    assert created.status_code == 201
    category_id = created.json()["id"]
    async with financial_engine.begin() as connection:
        original = await book(connection, owner=owner)
        await classify(
            connection,
            original,
            original.facts[0],
            kind="set_category",
            changes={"category_id": UUID(category_id), "category_origin": "manual"},
        )
        refund = await book(
            connection, ("30.00", "40.00"), owner=owner, occurred_on="2026-10-02"
        )
        await classify(
            connection,
            refund,
            refund.facts[0],
            kind="link_refund",
            changes={
                "kind": "refund",
                "refund_of_transaction_id": original.facts[0],
            },
        )
        last_day = await book(
            connection,
            owner=owner,
            account=refund.account,
            occurred_on="2026-10-03",
        )
    assert original.account != refund.account
    archived = await client.post(f"{CATEGORIES}/{category_id}/archive", headers=headers)
    assert archived.status_code == 200

    expected = {
        "id": str(refund.facts[0]),
        "account_id": str(refund.account),
        "occurred_on": "2026-10-02",
        "amount": "30.00",
        "description": "",
        "kind": "refund",
        "category_id": category_id,
        "category_origin": "inherited",
        "categorization_rule_id": None,
        "revision": 2,
        "refund_of_transaction_id": str(original.facts[0]),
        "refund_warning": None,
    }
    filtered = await client.get(
        TRANSACTIONS,
        params={
            "start_date": "2026-10-02",
            "end_date": "2026-10-03",
            "account_id": str(refund.account),
            "category_id": category_id,
            "kind": "refund",
        },
    )
    assert filtered.status_code == 200
    assert filtered.json() == {"items": [expected], "next_cursor": None}
    assert (await client.get(f"{TRANSACTIONS}/{refund.facts[0]}")).json() == expected

    for params, identities in (
        ({"category_id": category_id}, [refund.facts[0], original.facts[0]]),
        ({"kind": "income"}, [refund.facts[1]]),
        ({"account_id": str(original.account)}, [original.facts[0]]),
        ({"end_date": "2026-10-02"}, [original.facts[0]]),
        ({"start_date": "2026-10-03"}, [last_day.facts[0]]),
    ):
        response = await client.get(TRANSACTIONS, params=params)
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [
            str(identity) for identity in identities
        ]

    original_path = f"{TRANSACTIONS}/{original.facts[0]}"
    for selected in (None, await create_category(client, "expense")):
        original_view = (await client.get(original_path)).json()
        changed = await change_category(
            client, original.facts[0], selected, original_view["revision"]
        )
        assert changed.status_code == 200
        expected["category_id"] = selected
        assert (
            await client.get(f"{TRANSACTIONS}/{refund.facts[0]}")
        ).json() == expected
        assert (
            await client.get(TRANSACTIONS, params={"category_id": category_id})
        ).json()["items"] == []
        if selected is not None:
            page = await client.get(TRANSACTIONS, params={"category_id": selected})
            assert page.json()["items"][0] == expected

    rejected = await change_category(client, refund.facts[0], None, 2)
    assert rejected.status_code == 409


async def test_manual_category_persists_audit_and_replays_the_original_result(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, "expense")
    async with financial_engine.begin() as connection:
        value = await book(connection, owner=owner)
        history = await confirmation(connection, value)
        balance = await confirmation(connection, value, balance=True)
        fact = value.facts[0]
        before = await snapshot(connection, fact)
    async with financial_engine.begin() as connection:
        await archive_account(connection, value)

    original_view = (await client.get(f"{TRANSACTIONS}/{fact}")).json()
    request_id = uuid4()
    applied = await change_category(client, fact, category, 1, request_id)
    assert applied.status_code == 200
    assert applied.headers["cache-control"] == "no-store"
    assert applied.json() == {
        "id": str(fact),
        "category_id": category,
        "category_origin": "manual",
        "categorization_rule_id": None,
        "revision": 2,
    }

    assert (
        await client.post(
            f"{CATEGORIES}/{category}/archive", headers=write_headers(client)
        )
    ).status_code == 200
    no_op_id = uuid4()
    no_op = await change_category(client, fact, category, 2, no_op_id)
    assert no_op.status_code == 200 and no_op.json() == applied.json()

    cleared = await change_category(client, fact, None, 2, no_op_id)
    assert cleared.status_code == 200
    assert cleared.json() == applied.json() | {"category_id": None, "revision": 3}
    assert (await client.get(f"{TRANSACTIONS}/{fact}")).json() == (
        original_view | cleared.json()
    )
    assert (await change_category(client, fact, None, 2)).status_code == 409
    assert (await change_category(client, fact, None, 2, request_id)).status_code == 409
    assert (
        await change_category(client, fact, None, 3, value.action)
    ).status_code == 409
    replayed = await change_category(client, fact, category, 1, request_id)
    assert replayed.status_code == 200 and replayed.json() == applied.json()

    async with financial_engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT a.id, a.action_type, a.account_id, a.details, "
                "i.before_state, i.after_state FROM financial_actions a "
                "JOIN financial_action_transactions i ON i.action_id=a.id "
                "WHERE a.request_id IN (:assign, :clear) ORDER BY i.after_state->>'revision'"
            ),
            {"assign": request_id, "clear": no_op_id},
        )
        assignment, removal = rows.all()
        assert assignment.action_type == removal.action_type == "set_category"
        assert assignment.account_id == removal.account_id == value.account
        assert assignment.details["accepted_plan"]["parameters"] == {
            "transaction_id": str(fact),
            "category_id": category,
            "expected_revision": 1,
        }
        assert assignment.before_state == before
        assert assignment.after_state == before | {
            "category_id": category,
            "category_origin": "manual",
            "last_action_id": str(assignment.id),
            "revision": 2,
        }
        assert removal.before_state == assignment.after_state
        assert removal.after_state == await snapshot(connection, fact)
        assert removal.after_state == assignment.after_state | {
            "category_id": None,
            "last_action_id": str(removal.id),
            "revision": 3,
        }
        invariants = await connection.execute(
            text(
                "SELECT a.facts_version,h.revocation_action_id,b.revocation_action_id "
                "FROM accounts a JOIN history_confirmations h ON h.account_id=a.id "
                "JOIN balance_confirmations b ON b.account_id=a.id "
                "WHERE a.id=:account AND h.id=:history AND b.id=:balance"
            ),
            {"account": value.account, "history": history, "balance": balance},
        )
        assert invariants.one() == (1, None, None)

    async with financial_engine.begin() as connection:
        await cancel(connection, value)
    assert (await change_category(client, fact, None, 3)).status_code == 404
    replayed = await change_category(client, fact, category, 1, request_id)
    assert replayed.status_code == 200 and replayed.json() == applied.json()


async def test_rule_assignment_becomes_manual_only_for_active_category(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, "income")
    rule = await client.post(
        "/api/v1/categorization-rules",
        json={
            "category_id": category,
            "pattern": "x",
            "priority": 1,
            "is_active": True,
        },
        headers=write_headers(client),
    )
    assert rule.status_code == 201
    async with financial_engine.begin() as connection:
        assignment = (UUID(category), UUID(rule.json()["id"]))
        value = await book(
            connection,
            ("10.00", "20.00", "30.00"),
            owner=owner,
            rule_assignments={0: assignment, 1: assignment},
        )
    first, second, empty = value.facts
    original = (await client.get(f"{TRANSACTIONS}/{first}")).json()
    assert original["category_origin"] == "rule"
    assert original["categorization_rule_id"] == rule.json()["id"]
    manual = await change_category(client, first, category, 1)
    assert manual.status_code == 200
    assert manual.json() == {
        "id": str(first),
        "category_id": category,
        "category_origin": "manual",
        "categorization_rule_id": None,
        "revision": 2,
    }

    archived = await client.post(
        f"{CATEGORIES}/{category}/archive", headers=write_headers(client)
    )
    assert archived.status_code == 200
    before_rejection = (await client.get(f"{TRANSACTIONS}/{second}")).json()
    assert before_rejection["category_origin"] == "rule"
    assert before_rejection["categorization_rule_id"] == rule.json()["id"]
    for rejected in (
        await change_category(client, second, category, 1),
        await change_category(client, empty, category, 1),
    ):
        assert rejected.status_code == 409
    assert (await client.get(f"{TRANSACTIONS}/{second}")).json() == before_rejection
    decisions = {first: manual.json()}
    for fact in (second, empty):
        cleared = await change_category(client, fact, None, 1)
        assert cleared.status_code == 200
        assert cleared.json() == {
            "id": str(fact),
            "category_id": None,
            "category_origin": "manual",
            "categorization_rule_id": None,
            "revision": 2,
        }
        decisions[fact] = cleared.json()

    replacement = await create_category(client, "income")
    edited = await client.patch(
        rule.headers["location"],
        headers=write_headers(client),
        json={"category_id": replacement, "is_active": True},
    )
    assert edited.status_code == 200
    assert edited.json()["category_id"] == replacement
    assert edited.json()["is_active"] is True
    for fact, decision in decisions.items():
        read = await client.get(f"{TRANSACTIONS}/{fact}")
        assert read.status_code == 200
        assert {field: read.json()[field] for field in decision} == decision


async def test_category_write_validates_owners_direction_and_kind(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    other_owner = UUID((await other.get(f"{AUTH}/me")).json()["id"])
    expense = await create_category(client, "expense")
    income = await create_category(client, "income")
    foreign_category = await create_category(other, "expense")
    async with financial_engine.begin() as connection:
        own = await book(
            connection, ("-100.00", "-20.00", "-30.00", "40.00", "-50.00"), owner=owner
        )
        foreign = await book(connection, owner=other_owner)
        expense_fact, unclassified, outgoing, positive, negative = own.facts
        await classify(connection, own, unclassified)
        await transfer(connection, own, outgoing)
        for fact in (positive, negative):
            await classify(connection, own, fact)
            await classify(
                connection,
                own,
                fact,
                kind="confirm_unlinked_refund",
                changes={"kind": "refund", "category_origin": "manual"},
                consents=["unlinked_refund", "unverified_limit"],
            )
        refund_before = await snapshot(connection, positive)

    missing = await change_category(client, uuid4(), expense, 1)
    assert missing.status_code == 404
    for response in (
        await change_category(client, foreign.facts[0], expense, 1),
        await change_category(client, expense_fact, foreign_category, 1),
        await change_category(client, expense_fact, str(uuid4()), 1),
    ):
        assert response.status_code == 404 and response.json() == missing.json()
    for fact, category, revision in (
        (expense_fact, income, 1),
        (unclassified, None, 2),
        (outgoing, expense, 2),
        (positive, income, 3),
        (negative, expense, 3),
    ):
        response = await change_category(client, fact, category, revision)
        assert response.status_code == 409
    for fact, category in ((positive, expense), (negative, income)):
        response = await change_category(client, fact, category, 3)
        assert response.status_code == 200
        assert response.json()["category_id"] == category
    async with financial_engine.connect() as connection:
        refund_after = await snapshot(connection, positive)
        assert refund_after["refund_action_id"] == refund_before["refund_action_id"]
        assert refund_after["kind"] == "refund"


@pytest.mark.parametrize("same_request", [False, True])
async def test_concurrent_category_changes_apply_one_revision(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    same_request: bool,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, "expense")
    other_category = (
        category if same_request else await create_category(client, "expense")
    )
    async with financial_engine.begin() as connection:
        value = await book(connection, owner=owner)
    fact = value.facts[0]
    request_id = uuid4()
    responses = await asyncio.gather(
        change_category(client, fact, category, 1, request_id),
        change_category(
            client, fact, other_category, 1, request_id if same_request else uuid4()
        ),
    )
    assert sorted(response.status_code for response in responses) == (
        [200, 200] if same_request else [200, 409]
    )
    written = (await client.get(f"{TRANSACTIONS}/{fact}")).json()
    assert written["revision"] == 2
    for response in responses:
        if response.status_code == 200:
            assert response.json()["category_id"] == written["category_id"]
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_action_transactions WHERE transaction_id=:id"
                ),
                {"id": fact},
            )
            == 2
        )  # Import and one manual change.


@pytest.mark.parametrize("archive_first", [False, True])
async def test_category_archive_and_assignment_observe_commit_order(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    archive_first: bool,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, "expense")
    async with financial_engine.begin() as connection:
        value = await book(connection, owner=owner)
    fact = value.facts[0]

    pending = None
    try:
        async with financial_engine.begin() as holder:
            if archive_first:
                await holder.execute(
                    text(
                        "UPDATE categories SET archived_at=clock_timestamp() WHERE id=:id"
                    ),
                    {"id": UUID(category)},
                )
                pending = asyncio.create_task(
                    change_category(client, fact, category, 1)
                )
            else:
                async with AsyncSession(
                    bind=holder, autobegin=False, expire_on_commit=False
                ) as session:
                    written = await set_transaction_category(
                        session,
                        user_id=owner,
                        transaction_id=fact,
                        category_id=UUID(category),
                        expected_revision=1,
                        request_id=uuid4(),
                    )
                assert written.category_id == UUID(category)
                pending = asyncio.create_task(
                    client.post(
                        f"{CATEGORIES}/{category}/archive",
                        headers=write_headers(client),
                    )
                )
            await wait_for_blocked_writer(holder, pending)
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == (409 if archive_first else 200)
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    written_view = (await client.get(f"{TRANSACTIONS}/{fact}")).json()
    assert written_view["category_id"] == (None if archive_first else category)
    assert written_view["revision"] == (1 if archive_first else 2)


async def wait_for_blocked_writer(
    holder: AsyncConnection, pending: asyncio.Task[httpx.Response]
) -> None:
    async with asyncio.timeout(5):
        while not await holder.scalar(
            text(
                "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))"
            )
        ):
            assert not pending.done(), "Writer finished before waiting for the owner."
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("command", ["category", "kind"])
async def test_deferred_audit_failure_rolls_back_the_whole_command(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = UUID(await create_category(client, "expense"))
    async with financial_engine.begin() as connection:
        value = await book(connection, ("-100.00", "-25.00"), owner=owner)
        fact_id, unrelated_id = value.facts
        if command == "kind":
            await classify(
                connection,
                value,
                fact_id,
                kind="set_category",
                changes={"category_id": category, "category_origin": "manual"},
            )
        before = await snapshot(connection, fact_id)
    request_id = uuid4()
    write = TransactionRepository._record_change
    flushed = False

    async with create_session_factory(financial_engine)() as session:

        async def add_unplanned_audit(
            self: TransactionRepository,
            fact: Transaction,
            before_state: TransactionState,
            *,
            action_id: UUID,
        ) -> TransactionState:
            nonlocal flushed
            after = await write(self, fact, before_state, action_id=action_id)
            session.add(
                FinancialActionTransaction(
                    user_id=owner,
                    action_id=action_id,
                    transaction_id=unrelated_id,
                    before_state={},
                    after_state=after.model_dump(mode="json"),
                )
            )
            await session.flush()
            flushed = True
            return after

        monkeypatch.setattr(
            TransactionRepository, "_record_change", add_unplanned_audit
        )
        with pytest.raises(DatabaseError):
            if command == "kind":
                await set_transaction_kind(
                    session,
                    user_id=owner,
                    transaction_id=fact_id,
                    kind="unclassified",
                    expected_revision=2,
                    request_id=request_id,
                    clear_category=True,
                )
            else:
                await set_transaction_category(
                    session,
                    user_id=owner,
                    transaction_id=fact_id,
                    category_id=category,
                    expected_revision=1,
                    request_id=request_id,
                )

    assert flushed
    async with financial_engine.connect() as connection:
        assert await snapshot(connection, fact_id) == before
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM financial_actions WHERE request_id=:id"),
                {"id": request_id},
            )
            == 0
        )
        assert await connection.scalar(
            text(
                "SELECT count(*) FROM financial_action_transactions WHERE user_id=:id"
            ),
            {"id": owner},
        ) == (3 if command == "kind" else 2)


@pytest.mark.parametrize(
    ("amount", "ordinary_kind", "origin"),
    [
        ("-100.00", "expense", "manual"),
        ("100.00", "income", "rule"),
        ("-100.00", "expense", "manual_none"),
    ],
)
async def test_kind_change_persists_audit_and_replays_the_original_result(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    amount: str,
    ordinary_kind: str,
    origin: str,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category_id = (
        UUID(await create_category(client, ordinary_kind))
        if origin != "manual_none"
        else None
    )
    rule_assignments = None
    if origin == "rule":
        assert category_id is not None
        rule = await client.post(
            "/api/v1/categorization-rules",
            json={
                "category_id": str(category_id),
                "pattern": "x",
                "priority": 1,
                "is_active": True,
            },
            headers=write_headers(client),
        )
        assert rule.status_code == 201
        rule_assignments = {0: (category_id, UUID(rule.json()["id"]))}
    async with financial_engine.begin() as connection:
        value = await book(
            connection, (amount,), owner=owner, rule_assignments=rule_assignments
        )
        history = await confirmation(connection, value)
        balance = await confirmation(connection, value, balance=True)
        fact = value.facts[0]
        if rule_assignments is None:
            await classify(
                connection,
                value,
                fact,
                kind="set_category",
                changes={"category_id": category_id, "category_origin": "manual"},
            )
        before = await snapshot(connection, fact)
    async with financial_engine.begin() as connection:
        await archive_account(connection, value)

    original_view = (await client.get(f"{TRANSACTIONS}/{fact}")).json()
    original_revision = 1 if origin == "rule" else 2
    assert original_view["revision"] == original_revision
    changed_revision = original_revision + 1
    request_id = uuid4()
    no_op = await change_kind(
        client, fact, ordinary_kind, original_revision, request_id
    )
    assert no_op.status_code == 200 and no_op.json()["revision"] == original_revision
    assert no_op.json()["category_id"] == original_view["category_id"]
    if category_id is not None:
        rejected = await change_kind(
            client, fact, "unclassified", original_revision, request_id
        )
        assert rejected.status_code == 409
        assert (await client.get(f"{TRANSACTIONS}/{fact}")).json() == original_view
    clear_category = category_id is not None
    changed = await change_kind(
        client,
        fact,
        "unclassified",
        original_revision,
        request_id,
        clear_category=clear_category,
    )
    assert changed.status_code == 200
    assert changed.headers["cache-control"] == "no-store"
    assert changed.json() == {
        "id": str(fact),
        "kind": "unclassified",
        "category_id": None,
        "category_origin": "none",
        "categorization_rule_id": None,
        "revision": changed_revision,
    }
    new_view = original_view | changed.json()
    assert (await client.get(f"{TRANSACTIONS}/{fact}")).json() == new_view
    assert (await client.get(TRANSACTIONS, params={"kind": "unclassified"})).json()[
        "items"
    ] == [new_view]
    assert (await client.get(TRANSACTIONS, params={"kind": ordinary_kind})).json()[
        "items"
    ] == []

    wrong_kind = "income" if ordinary_kind == "expense" else "expense"
    for rejected in (
        await change_kind(client, fact, wrong_kind, changed_revision),
        await change_kind(client, fact, ordinary_kind, original_revision),
        await change_kind(client, fact, ordinary_kind, changed_revision, request_id),
        await change_kind(client, fact, ordinary_kind, changed_revision, value.action),
    ):
        assert rejected.status_code == 409
    restored = await change_kind(client, fact, ordinary_kind, changed_revision)
    assert restored.status_code == 200
    assert restored.json() == changed.json() | {
        "kind": ordinary_kind,
        "revision": changed_revision + 1,
    }

    async with financial_engine.connect() as connection:
        audit = (
            await connection.execute(
                text(
                    "SELECT a.id, a.action_type, a.account_id, a.details, "
                    "i.before_state, i.after_state FROM financial_actions a "
                    "JOIN financial_action_transactions i ON i.action_id=a.id "
                    "WHERE a.request_id=:request_id"
                ),
                {"request_id": request_id},
            )
        ).one()
        assert audit.action_type == "set_kind"
        assert audit.account_id == value.account
        assert audit.details["accepted_plan"]["parameters"] == {
            "transaction_id": str(fact),
            "kind": "unclassified",
            "expected_revision": original_revision,
            "clear_category": clear_category,
        }
        assert audit.before_state == before
        assert audit.after_state == before | {
            "kind": "unclassified",
            "category_id": None,
            "category_origin": "none",
            "categorization_rule_id": None,
            "last_action_id": str(audit.id),
            "revision": changed_revision,
        }
        invariants = await connection.execute(
            text(
                "SELECT a.facts_version,h.revocation_action_id,b.revocation_action_id,"
                "t.source_movement_id,accepted.details->'result'->'classifications'->0"
                "->'state'->>'kind' FROM accounts a "
                "JOIN history_confirmations h ON h.account_id=a.id "
                "JOIN balance_confirmations b ON b.account_id=a.id "
                "JOIN transactions t ON t.account_id=a.id "
                "JOIN financial_actions accepted ON accepted.id=:accepted "
                "WHERE a.id=:account AND h.id=:history AND b.id=:balance AND t.id=:fact"
            ),
            {
                "account": value.account,
                "history": history,
                "balance": balance,
                "fact": fact,
                "accepted": value.action,
            },
        )
        assert invariants.one() == (1, None, None, value.movements[0], ordinary_kind)

    recategorized = await change_category(
        client,
        fact,
        str(category_id) if category_id is not None else None,
        restored.json()["revision"],
    )
    assert recategorized.status_code == 200
    assert recategorized.json()["category_id"] == (
        str(category_id) if category_id is not None else None
    )
    assert recategorized.json()["category_origin"] == "manual"
    assert recategorized.json()["revision"] == restored.json()["revision"] + 1

    replayed = await change_kind(
        client,
        fact,
        "unclassified",
        original_revision,
        request_id,
        clear_category=clear_category,
    )
    assert replayed.status_code == 200 and replayed.json() == changed.json()
    async with financial_engine.begin() as connection:
        await cancel(connection, value)
    assert (
        await change_kind(client, fact, "unclassified", changed_revision + 1)
    ).status_code == 404
    replayed = await change_kind(
        client,
        fact,
        "unclassified",
        original_revision,
        request_id,
        clear_category=clear_category,
    )
    assert replayed.status_code == 200 and replayed.json() == changed.json()


async def test_kind_change_preserves_relationships_and_owner_scope(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        value = await book(
            connection, ("-100.00", "30.00", "40.00", "-50.00"), owner=owner
        )
        original, linked, unlinked, outgoing = value.facts
        await classify(
            connection,
            value,
            linked,
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": original},
        )
        await classify(connection, value, unlinked)
        await classify(
            connection,
            value,
            unlinked,
            kind="confirm_unlinked_refund",
            changes={"kind": "refund", "category_origin": "manual"},
            consents=["unlinked_refund", "unverified_limit"],
        )
        await transfer(connection, value, outgoing)
        before = [await snapshot(connection, fact) for fact in value.facts]

    missing = await change_kind(other, uuid4(), "unclassified", 1)
    foreign = await change_kind(other, original, "unclassified", 1)
    assert missing.status_code == foreign.status_code == 404
    assert missing.json() == foreign.json()
    for fact, revision in ((original, 1), (linked, 2), (unlinked, 3), (outgoing, 2)):
        response = await change_kind(
            client, fact, "unclassified", revision, clear_category=True
        )
        assert (
            response.status_code == 409
            and response.json()["error"]["code"] == "conflict"
        )
    async with financial_engine.connect() as connection:
        assert [await snapshot(connection, fact) for fact in value.facts] == before


async def test_mixed_transfer_debit_stays_unclassified(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    amounts = ("-1010.00", "1000.00")
    async with financial_engine.begin() as connection:
        value = await book(connection, amounts, owner=owner, transfer_row=True)

    fact = value.facts[0]
    response = await change_kind(client, fact, "expense", 1)
    assert response.status_code == 409
    view = (await client.get(f"{TRANSACTIONS}/{fact}")).json()
    assert view["kind"] == "unclassified" and view["amount"] == amounts[0]
    assert view["revision"] == 1


@pytest.mark.parametrize("same_request", [False, True])
async def test_concurrent_kind_changes_apply_one_revision(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    same_request: bool,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        value = await book(connection, owner=owner)
    fact = value.facts[0]
    request_id = uuid4()
    responses = await asyncio.gather(
        change_kind(client, fact, "unclassified", 1, request_id),
        change_kind(
            client, fact, "unclassified", 1, request_id if same_request else uuid4()
        ),
    )
    assert sorted(response.status_code for response in responses) == (
        [200, 200] if same_request else [200, 409]
    )
    for response in responses:
        if response.status_code == 200:
            assert response.json()["revision"] == 2
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_action_transactions WHERE transaction_id=:id"
                ),
                {"id": fact},
            )
            == 2
        )


async def test_replay_of_legacy_confirmation_with_multiple_links_returns_conflict(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    runtime_postgres: TestPostgres,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    assert runtime_postgres.alembic("downgrade", "0017").returncode == 0
    try:
        async with financial_engine.begin() as connection:
            value = await book(connection, ("-100.00", "-50.00"), owner=owner)
            request_id = await confirm_transfers_in_one_action(connection, value)
    finally:
        result = runtime_postgres.alembic("upgrade", "head")
        assert result.returncode == 0, result.stderr

    fact = value.facts[0]
    async with financial_engine.begin() as connection:
        before = await snapshot(connection, fact)
    replay = await confirm_transfer(client, fact, request_id=request_id)
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "conflict"
    async with financial_engine.begin() as connection:
        assert await snapshot(connection, fact) == before


@pytest.mark.parametrize(
    ("amount", "role"), [("-100.00", "outgoing"), ("100.00", "incoming")]
)
async def test_confirm_one_transfer_side_and_replay_after_cancellation(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    amount: str,
    role: str,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        value = await book(connection, (amount,), owner=owner)
        fact = value.facts[0]
        before = await snapshot(connection, fact)

    request_id = uuid4()
    confirmed = await confirm_transfer(client, fact, request_id=request_id)
    assert confirmed.status_code == 200
    assert confirmed.headers["cache-control"] == "no-store"
    result = confirmed.json()
    assert result == {
        "transfer_link_id": result["transfer_link_id"],
        "status": "unmatched",
        "outgoing": None,
        "incoming": None,
    } | {role: {"id": str(fact), "revision": 2}}
    assert (await confirm_transfer(client, fact, 2)).status_code == 409
    assert (
        await confirm_transfer(client, fact, 2, request_id=request_id)
    ).status_code == 409
    assert (
        await confirm_transfer(client, fact, request_id=value.action)
    ).status_code == 409

    async with financial_engine.begin() as connection:
        record = (
            await connection.execute(
                text(
                    "SELECT l.id,l.outgoing_transaction_id,l.incoming_transaction_id,"
                    "a.id AS action_id,a.action_type,a.details,i.before_state,i.after_state "
                    "FROM transfer_links l "
                    "JOIN financial_actions a ON a.id=l.confirmation_action_id "
                    "JOIN financial_action_transactions i ON i.action_id=a.id "
                    "WHERE a.request_id=:request_id"
                ),
                {"request_id": request_id},
            )
        ).one()
        assert str(record.id) == result["transfer_link_id"]
        assert getattr(record, f"{role}_transaction_id") == fact
        assert record.action_type == "confirm_transfer"
        plan = record.details["accepted_plan"]
        assert plan["consents"] == ["own_accounts"]
        assert plan["parameters"]["transfer_links"] == [
            {
                "id": str(record.id),
                "outgoing_transaction_id": str(fact) if role == "outgoing" else None,
                "incoming_transaction_id": str(fact) if role == "incoming" else None,
            }
        ]
        assert record.before_state == before
        assert record.after_state == before | {
            "kind": "transfer",
            "revision": 2,
            "last_action_id": str(record.action_id),
        }
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 1
        await cancel(connection, value)
    assert (await confirm_transfer(client, fact, 2)).status_code == 404
    replay = await confirm_transfer(client, fact, request_id=request_id)
    assert replay.status_code == 200 and replay.json() == result


async def test_confirm_transfer_pair_on_different_dates_and_clear_category(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category_id = await create_category(client, "income")
    async with financial_engine.begin() as connection:
        outgoing = await book(connection, ("-100.10", "-3.00"), owner=owner)
        incoming = await book(
            connection, ("100.10",), owner=owner, occurred_on="2026-10-02"
        )
        history = await confirmation(connection, outgoing)
        balance = await confirmation(connection, outgoing, balance=True)
        out_id, fee_id = outgoing.facts
        in_id = incoming.facts[0]
    assigned = await change_category(client, in_id, category_id, 1)
    assert assigned.status_code == 200
    async with financial_engine.begin() as connection:
        await archive_account(connection, outgoing)

    views = {
        fact: (await client.get(f"{TRANSACTIONS}/{fact}")).json()
        for fact in (out_id, in_id)
    }
    for rejected in (
        await confirm_transfer(
            client, in_id, 1, counterpart=(out_id, 1), clear_categories=True
        ),
        await confirm_transfer(
            client, in_id, 2, counterpart=(out_id, 2), clear_categories=True
        ),
        await confirm_transfer(client, in_id, 2, counterpart=(out_id, 1)),
    ):
        assert rejected.status_code == 409
    confirmation_id = uuid4()
    confirmed = await confirm_transfer(
        client,
        in_id,
        2,
        counterpart=(out_id, 1),
        clear_categories=True,
        request_id=confirmation_id,
    )
    assert confirmed.status_code == 200
    assert confirmed.json() == {
        "transfer_link_id": confirmed.json()["transfer_link_id"],
        "status": "matched",
        "outgoing": {"id": str(out_id), "revision": 2},
        "incoming": {"id": str(in_id), "revision": 3},
    }
    for fact, revision in ((out_id, 2), (in_id, 3)):
        assert (await client.get(f"{TRANSACTIONS}/{fact}")).json() == views[fact] | {
            "kind": "transfer",
            "category_id": None,
            "category_origin": "none",
            "categorization_rule_id": None,
            "revision": revision,
        }
    for kind, expected in (
        ("transfer", [(str(in_id), "100.10"), (str(out_id), "-100.10")]),
        ("expense", [(str(fee_id), "-3.00")]),
        ("income", []),
    ):
        page = await client.get(TRANSACTIONS, params={"kind": kind})
        assert page.status_code == 200
        assert [
            (item["id"], item["amount"]) for item in page.json()["items"]
        ] == expected
    async with financial_engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT i.transaction_id,i.before_state->>'category_id' "
                "FROM financial_actions a JOIN financial_action_transactions i ON i.action_id=a.id "
                "WHERE a.request_id=:request_id"
            ),
            {"request_id": confirmation_id},
        )
        assert set(rows.all()) == {(out_id, None), (in_id, category_id)}
        invariants = await connection.execute(
            text(
                "SELECT a.facts_version,h.revocation_action_id,b.revocation_action_id "
                "FROM accounts a JOIN history_confirmations h ON h.account_id=a.id "
                "JOIN balance_confirmations b ON b.account_id=a.id "
                "WHERE h.id=:history AND b.id=:balance"
            ),
            {"history": history, "balance": balance},
        )
        assert invariants.one() == (2, None, None)
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 3


@pytest.mark.parametrize("category_first", [True, False])
async def test_manual_category_and_transfer_confirmation_observe_commit_order(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    category_first: bool,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, "expense")
    async with financial_engine.begin() as connection:
        outgoing = await book(connection, ("-100.00",), owner=owner)
        incoming = await book(connection, ("100.00",), owner=owner)
    out_id, in_id = outgoing.facts[0], incoming.facts[0]
    category_request, transfer_request = uuid4(), uuid4()

    pending = None
    try:
        async with financial_engine.begin() as holder:
            async with AsyncSession(
                bind=holder, autobegin=False, expire_on_commit=False
            ) as session:
                if category_first:
                    await set_transaction_category(
                        session,
                        user_id=owner,
                        transaction_id=out_id,
                        category_id=UUID(category),
                        expected_revision=1,
                        request_id=category_request,
                    )
                    pending = asyncio.create_task(
                        confirm_transfer(
                            client,
                            out_id,
                            counterpart=(in_id, 1),
                            clear_categories=True,
                            request_id=transfer_request,
                        )
                    )
                else:
                    await confirm_transfer_in_session(
                        session,
                        user_id=owner,
                        primary=TransferSide(out_id, 1),
                        counterpart=TransferSide(in_id, 1),
                        own_accounts=True,
                        request_id=transfer_request,
                    )
                    pending = asyncio.create_task(
                        change_category(client, out_id, category, 1, category_request)
                    )
            await wait_for_blocked_writer(holder, pending)
        rejected = await asyncio.wait_for(pending, timeout=5)
        assert rejected.status_code == 409
        assert rejected.json()["error"]["code"] == "conflict"
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    debit = (await client.get(f"{TRANSACTIONS}/{out_id}")).json()
    credit = (await client.get(f"{TRANSACTIONS}/{in_id}")).json()
    assert debit["revision"] == 2
    assert debit["kind"] == ("expense" if category_first else "transfer")
    assert debit["category_id"] == (category if category_first else None)
    assert debit["category_origin"] == ("manual" if category_first else "none")
    assert credit["revision"] == (1 if category_first else 2)
    assert credit["kind"] == ("income" if category_first else "transfer")
    async with financial_engine.connect() as connection:
        links = await connection.execute(
            text(
                "SELECT outgoing_transaction_id, incoming_transaction_id "
                "FROM transfer_links WHERE ended_by_action_id IS NULL"
            )
        )
        assert links.tuples().all() == ([] if category_first else [(out_id, in_id)])
        actions = await connection.execute(
            text(
                "SELECT request_id, action_type FROM financial_actions "
                "WHERE request_id IN (:category, :transfer)"
            ),
            {"category": category_request, "transfer": transfer_request},
        )
        expected = (
            (category_request, "set_category")
            if category_first
            else (transfer_request, "confirm_transfer")
        )
        assert actions.tuples().all() == [expected]


async def test_transfer_confirmation_rejects_invalid_sides(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    other_owner = UUID((await other.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        original = await book(connection, ("-100.00", "100.00"), owner=owner)
        other_account = await book(
            connection, ("-100.00", "99.99", "100.00"), owner=owner
        )
        foreign = await book(connection, ("100.00",), owner=other_owner)
        cancelled = await book(connection, ("100.00",), owner=owner)
        refunds = await book(connection, ("20.00",), owner=owner)
        await cancel(connection, cancelled)
        out_id, same_account = original.facts
        same_sign, wrong_amount, linked = other_account.facts
        refund = refunds.facts[0]
        await transfer(connection, other_account, None, linked)

    for invisible in (uuid4(), foreign.facts[0], cancelled.facts[0]):
        assert (await confirm_transfer(client, invisible)).status_code == 404
        assert (
            await confirm_transfer(client, out_id, counterpart=(invisible, 1))
        ).status_code == 404
    for candidate, revision in (
        (out_id, 1),
        (same_account, 1),
        (same_sign, 1),
        (wrong_amount, 1),
        (linked, 2),
    ):
        assert (
            await confirm_transfer(client, out_id, counterpart=(candidate, revision))
        ).status_code == 409
    async with financial_engine.begin() as connection:
        await classify(
            connection,
            refunds,
            refund,
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": out_id},
        )
    assert (await confirm_transfer(client, out_id)).status_code == 409
    assert (await confirm_transfer(client, refund, 2)).status_code == 409
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transfer_links")) == 1


async def test_mixed_transfer_can_confirm_only_the_credit(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        mixed = await book(
            connection, ("-1010.00", "1000.00"), owner=owner, transfer_row=True
        )
        exact_credit = await book(connection, ("1010.00",), owner=owner)
    out_id, in_id = mixed.facts
    assert (await confirm_transfer(client, out_id)).status_code == 409
    assert (
        await confirm_transfer(client, in_id, counterpart=(out_id, 1))
    ).status_code == 409
    assert (
        await confirm_transfer(client, out_id, counterpart=(exact_credit.facts[0], 1))
    ).status_code == 409
    confirmed = await confirm_transfer(client, in_id)
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "unmatched"
    debit = (await client.get(f"{TRANSACTIONS}/{out_id}")).json()
    assert (debit["kind"], debit["amount"], debit["revision"]) == (
        "unclassified",
        "-1010.00",
        1,
    )


async def test_concurrent_transfer_confirmations_share_one_side(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        outgoing = await book(connection, ("-100.00",), owner=owner)
        incoming = await book(connection, ("100.00", "100.00"), owner=owner)
    out_id = outgoing.facts[0]
    first, second = incoming.facts
    results = await asyncio.gather(
        confirm_transfer(client, first, counterpart=(out_id, 1)),
        confirm_transfer(client, second, counterpart=(out_id, 1)),
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transfer_links")) == 1
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM transactions WHERE kind='transfer'")
            )
            == 2
        )


async def test_transfer_pair_rolls_back_on_deferred_audit_failure(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        outgoing = await book(connection, ("-100.00",), owner=owner)
        incoming = await book(connection, ("100.00",), owner=owner)
        out_id, in_id = outgoing.facts[0], incoming.facts[0]
        before = [await snapshot(connection, fact) for fact in (out_id, in_id)]

    write = TransactionRepository._record_change
    flushed: list[UUID] = []

    async def write_with_inconsistent_audit(
        self: TransactionRepository,
        fact: Transaction,
        before_state: TransactionState,
        *,
        action_id: UUID,
    ) -> TransactionState:
        if fact.id == in_id:
            before_state = before_state.model_copy(update={"revision": 99})
        after = await write(self, fact, before_state, action_id=action_id)
        flushed.append(fact.id)
        return after

    request_id = uuid4()
    with monkeypatch.context() as patch:
        patch.setattr(
            TransactionRepository, "_record_change", write_with_inconsistent_audit
        )
        rejected = await confirm_transfer(
            client, out_id, counterpart=(in_id, 1), request_id=request_id
        )
    assert rejected.status_code == 500
    assert set(flushed) == {out_id, in_id}
    async with financial_engine.connect() as connection:
        assert [await snapshot(connection, fact) for fact in (out_id, in_id)] == before
        assert await connection.scalar(text("SELECT count(*) FROM transfer_links")) == 0
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_actions WHERE request_id=:request_id"
                ),
                {"request_id": request_id},
            )
            == 0
        )
    retried = await confirm_transfer(
        client, out_id, counterpart=(in_id, 1), request_id=request_id
    )
    assert retried.status_code == 200


async def test_transfer_change_completes_replaces_and_releases_a_pair(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category_id = await create_category(client, "income")
    async with financial_engine.begin() as connection:
        debit = await book(connection, ("-100.10", "-10.00"), owner=owner)
        credit = await book(
            connection, ("100.10", "100.10"), owner=owner, occurred_on="2026-10-02"
        )
        history = await confirmation(connection, debit)
        balance = await confirmation(connection, debit, balance=True)
    async with financial_engine.begin() as connection:
        await archive_account(connection, debit)
    outgoing, fee = debit.facts
    first, replacement = credit.facts
    immutable_fields = ("account_id", "amount", "occurred_on", "description")
    original_values = {}
    for identity in (outgoing, fee, first, replacement):
        body = (await client.get(f"{TRANSACTIONS}/{identity}")).json()
        original_values[identity] = {field: body[field] for field in immutable_fields}

    confirmed = await confirm_transfer(client, outgoing)
    assert confirmed.status_code == 200
    preview = await preview_transfer_change(client, outgoing, first)
    complete = transfer_change_command(preview, first)
    assert preview.json()["current_link"] == confirmed.json()
    assert preview.json()["required_consents"] == ["own_accounts"]
    assert preview.json()["proposed_outgoing_id"] == str(outgoing)
    assert preview.json()["proposed_incoming_id"] == str(first)
    duplicate_preview = await preview_transfer_change(client, outgoing, first)
    assert duplicate_preview.json() == preview.json()
    completed = await change_transfer(client, outgoing, complete)
    assert completed.status_code == 200
    assert (
        completed.json()["ended_transfer_link_id"]
        == confirmed.json()["transfer_link_id"]
    )
    assert completed.json()["new_link"]["status"] == "matched"

    categorized = await change_category(client, replacement, category_id, 1)
    assert categorized.status_code == 200
    preview = await preview_transfer_change(client, outgoing, replacement)
    replace = transfer_change_command(preview, replacement)
    changes = {item["id"]: item for item in preview.json()["affected"]}
    assert changes[str(first)]["after_kind"] == "unclassified"
    assert changes[str(replacement)]["before_category_id"] == category_id
    assert changes[str(replacement)]["after_category_id"] is None
    assert changes[str(replacement)]["amount"] == "100.10"
    assert preview.json()["required_consents"] == ["own_accounts", "clear_categories"]
    assert (await change_transfer(client, outgoing, replace)).status_code == 409
    replace["clear_categories"] = True
    replaced = await change_transfer(client, outgoing, replace)
    assert replaced.status_code == 200
    assert replaced.json()["new_link"]["outgoing"] == {
        "id": str(outgoing),
        "revision": 4,
    }
    assert replaced.json()["new_link"]["incoming"] == {
        "id": str(replacement),
        "revision": 3,
    }
    assert {item["id"]: item["kind"] for item in replaced.json()["affected"]} == {
        str(outgoing): "transfer",
        str(first): "unclassified",
        str(replacement): "transfer",
    }
    income_filter = {"kind": "income", "account_id": str(credit.account)}
    income = await client.get(TRANSACTIONS, params=income_filter)
    assert income.status_code == 200 and income.json()["items"] == []
    assert (await change_kind(client, first, "income", 3)).status_code == 200
    income = await client.get(TRANSACTIONS, params=income_filter)
    assert [item["id"] for item in income.json()["items"]] == [str(first)]

    preview = await preview_transfer_change(client, replacement)
    unlink = transfer_change_command(preview)
    assert preview.json()["required_consents"] == []
    unlinked = await change_transfer(client, replacement, unlink)
    assert unlinked.status_code == 200
    assert (
        unlinked.json()["ended_transfer_link_id"]
        == replaced.json()["new_link"]["transfer_link_id"]
    )
    assert unlinked.json()["new_link"] is None
    assert {item["kind"] for item in unlinked.json()["affected"]} == {"unclassified"}
    for identity, original in original_values.items():
        body = (await client.get(f"{TRANSACTIONS}/{identity}")).json()
        assert {field: body[field] for field in immutable_fields} == original
    assert (await change_transfer(client, outgoing, replace)).json() == replaced.json()
    assert (
        await change_transfer(client, outgoing, replace | {"clear_categories": False})
    ).status_code == 409
    fee_view = (await client.get(f"{TRANSACTIONS}/{fee}")).json()
    assert (fee_view["kind"], fee_view["amount"], fee_view["revision"]) == (
        "expense",
        "-10.00",
        1,
    )

    async with financial_engine.begin() as connection:
        links = (
            await connection.execute(
                text("SELECT id,ended_by_action_id FROM transfer_links")
            )
        ).all()
        assert len(links) == 3 and all(link.ended_by_action_id for link in links)
        audit = (
            await connection.execute(
                text(
                    "SELECT a.action_type, i.transaction_id, i.before_state->>'kind', "
                    "i.after_state->>'kind', i.after_state->>'revision' "
                    "FROM financial_actions a JOIN financial_action_transactions i "
                    "ON i.action_id=a.id WHERE a.request_id=:request_id"
                ),
                {"request_id": UUID(str(replace["request_id"]))},
            )
        ).all()
        assert set(audit) == {
            ("replace_transfer", outgoing, "transfer", "transfer", "4"),
            ("replace_transfer", first, "transfer", "unclassified", "3"),
            ("replace_transfer", replacement, "income", "transfer", "3"),
        }
        evidence = await connection.scalar(
            text("SELECT details FROM financial_actions WHERE request_id=:request_id"),
            {"request_id": UUID(str(replace["request_id"]))},
        )
        assert (
            evidence["accepted_plan"]["parameters"]["request"]["preview_digest"]
            == replace["preview_digest"]
        )
        invariants = await connection.execute(
            text(
                "SELECT a.facts_version,h.revocation_action_id,b.revocation_action_id "
                "FROM accounts a JOIN history_confirmations h ON h.account_id=a.id "
                "JOIN balance_confirmations b ON b.account_id=a.id "
                "WHERE h.id=:history AND b.id=:balance"
            ),
            {"history": history, "balance": balance},
        )
        assert invariants.one() == (2, None, None)
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 4
        await cancel(connection, credit)
    assert (
        await change_transfer(client, replacement, unlink)
    ).json() == unlinked.json()


async def test_transfer_change_unlinks_single_side_before_pairing(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        debit = await book(connection, ("-100.00",), owner=owner)
        credit = await book(connection, ("100.00",), owner=owner)
    outgoing, incoming = debit.facts[0], credit.facts[0]
    for identity in (outgoing, incoming):
        assert (await confirm_transfer(client, identity)).status_code == 200
    assert (
        await preview_transfer_change(client, outgoing, incoming)
    ).status_code == 409
    preview = await preview_transfer_change(client, incoming)
    unlinked = await change_transfer(client, incoming, transfer_change_command(preview))
    assert unlinked.status_code == 200
    assert unlinked.json()["affected"] == [
        {"id": str(incoming), "kind": "unclassified", "revision": 3}
    ]
    assert (await preview_transfer_change(client, incoming)).status_code == 409
    preview = await preview_transfer_change(client, outgoing, incoming)
    paired = await change_transfer(
        client, outgoing, transfer_change_command(preview, incoming)
    )
    assert paired.status_code == 200
    assert paired.json()["new_link"]["incoming"]["revision"] == 4


async def test_transfer_change_pairs_partial_return_without_changing_original(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        debit = await book(connection, ("-100.00",), owner=owner)
        credit = await book(connection, ("100.00",), owner=owner)
        reverse_debit = await book(
            connection, ("-40.00",), owner=owner, account=credit.account
        )
        reverse_credit = await book(
            connection, ("40.00",), owner=owner, account=debit.account
        )
    outgoing, incoming = debit.facts[0], credit.facts[0]
    original = await confirm_transfer(client, outgoing, counterpart=(incoming, 1))
    assert original.status_code == 200
    anchor, counterpart = reverse_credit.facts[0], reverse_debit.facts[0]
    assert (await confirm_transfer(client, anchor)).status_code == 200
    preview = await preview_transfer_change(client, anchor, counterpart)
    paired = await change_transfer(
        client, anchor, transfer_change_command(preview, counterpart)
    )
    assert paired.status_code == 200
    assert paired.json()["new_link"]["incoming"]["id"] == str(anchor)
    assert paired.json()["new_link"]["outgoing"]["id"] == str(counterpart)
    original_preview = await preview_transfer_change(client, outgoing)
    assert original_preview.json()["current_link"] == original.json()


async def test_transfer_change_rejects_bad_candidates_and_requires_access(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    other_owner = UUID((await other.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        credit = await book(connection, ("100.00", "-100.00"), owner=owner)
        candidates = await book(
            connection, ("-99.99", "100.00", "-100.00"), owner=owner
        )
        mixed = await book(
            connection, ("-100.00", "90.00"), owner=owner, transfer_row=True
        )
        foreign = await book(connection, ("-100.00",), owner=other_owner)
        cancelled = await book(connection, ("-100.00",), owner=owner)
        await cancel(connection, cancelled)
        refund = await book(connection, ("10.00",), owner=owner)
        await classify(
            connection,
            refund,
            refund.facts[0],
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": candidates.facts[2]},
        )
    anchor, same_account = credit.facts
    assert (await confirm_transfer(client, anchor)).status_code == 200
    hidden = (await preview_transfer_change(client, anchor, uuid4())).json()
    for candidate in (foreign.facts[0], cancelled.facts[0], uuid4()):
        preview = await preview_transfer_change(client, anchor, candidate)
        assert preview.status_code == 404 and preview.json() == hidden
        denied = await change_transfer(
            client,
            anchor,
            {
                "operation": "replace",
                "counterpart_transaction_id": str(candidate),
                "own_accounts": True,
                "request_id": str(uuid4()),
                "preview_digest": "0" * 64,
            },
        )
        assert denied.status_code == 404 and denied.json() == hidden
    assert (await preview_transfer_change(other, anchor)).status_code == 404
    for candidate in (
        anchor,
        same_account,
        *candidates.facts,
        mixed.facts[0],
        refund.facts[0],
    ):
        assert (
            await preview_transfer_change(client, anchor, candidate)
        ).status_code == 409
    for suffix in ("", "/preview"):
        url = transfer_change_url(anchor) + suffix
        for headers in ({}, {"Origin": ORIGIN}):
            denied = await client.post(url, headers=headers, content=b"{")
            assert denied.status_code == 403
            assert denied.headers["cache-control"] == "no-store"
        invalid = await client.post(
            url,
            headers=write_headers(client),
            json={"operation": "unlink", "counterpart_transaction_id": str(anchor)},
        )
        assert invalid.status_code == 422


async def test_transfer_change_rejects_stale_preview_and_serializes_with_unlink(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        debit = await book(connection, ("-100.00",), owner=owner)
        credit = await book(connection, ("100.00", "100.00"), owner=owner)
    outgoing = debit.facts[0]
    first, replacement = credit.facts
    assert (
        await confirm_transfer(client, outgoing, counterpart=(first, 1))
    ).status_code == 200
    preview = await preview_transfer_change(client, outgoing, replacement)
    stale = transfer_change_command(preview, replacement)
    assert (
        await change_kind(client, replacement, "unclassified", 1)
    ).status_code == 200
    assert (await change_transfer(client, outgoing, stale)).status_code == 409

    preview = await preview_transfer_change(client, outgoing, replacement)
    replace = transfer_change_command(preview, replacement)
    unlink = transfer_change_command(await preview_transfer_change(client, outgoing))
    outcomes = await asyncio.gather(
        change_transfer(client, outgoing, replace),
        change_transfer(client, outgoing, unlink),
    )
    assert sorted(response.status_code for response in outcomes) == [200, 409]
    async with financial_engine.connect() as connection:
        assert await connection.scalar(
            text("SELECT count(*) FROM transfer_links WHERE ended_by_action_id IS NULL")
        ) == int(outcomes[0].status_code == 200)


async def test_replacing_transfer_rolls_back_both_link_versions_on_audit_failure(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        debit = await book(connection, ("-100.00",), owner=owner)
        credit = await book(connection, ("100.00", "100.00"), owner=owner)
    outgoing = debit.facts[0]
    first, replacement = credit.facts
    assert (
        await confirm_transfer(client, outgoing, counterpart=(first, 1))
    ).status_code == 200
    preview = await preview_transfer_change(client, outgoing, replacement)
    replace = transfer_change_command(preview, replacement)
    async with financial_engine.connect() as connection:
        before = [
            await snapshot(connection, identity)
            for identity in (outgoing, first, replacement)
        ]
    record_change = TransactionRepository._record_change
    flushed: list[UUID] = []

    async def record_bad_audit(
        self: TransactionRepository,
        fact: Transaction,
        before_state: TransactionState,
        *,
        action_id: UUID,
    ) -> TransactionState:
        if fact.id == first:
            before_state = before_state.model_copy(update={"revision": 99})
        state = await record_change(self, fact, before_state, action_id=action_id)
        flushed.append(fact.id)
        return state

    with monkeypatch.context() as patch:
        patch.setattr(TransactionRepository, "_record_change", record_bad_audit)
        assert (await change_transfer(client, outgoing, replace)).status_code == 500
    assert set(flushed) == {outgoing, first, replacement}
    async with financial_engine.connect() as connection:
        after = [
            await snapshot(connection, identity)
            for identity in (outgoing, first, replacement)
        ]
        assert after == before
        links = await connection.scalars(
            text("SELECT ended_by_action_id FROM transfer_links")
        )
        assert links.all() == [None]
    assert (await change_transfer(client, outgoing, replace)).status_code == 200


async def refund_preview(
    client: httpx.AsyncClient, fact_id: UUID, choice: dict[str, object]
) -> httpx.Response:
    return await client.post(
        f"{TRANSACTIONS}/{fact_id}/refund-change/preview",
        headers=write_headers(client),
        json=choice,
    )


async def refund_command(
    client: httpx.AsyncClient,
    fact_id: UUID,
    choice: dict[str, object],
    **consents: bool,
) -> dict[str, object]:
    preview = await refund_preview(client, fact_id, choice)
    assert preview.status_code == 200, preview.json()
    return (
        choice
        | consents
        | {
            "request_id": str(uuid4()),
            "preview_digest": preview.json()["preview_digest"],
        }
    )


async def submit_refund(
    client: httpx.AsyncClient, fact_id: UUID, payload: dict[str, object]
) -> httpx.Response:
    return await client.post(
        f"{TRANSACTIONS}/{fact_id}/refund-change",
        headers=write_headers(client),
        json=payload,
    )


@pytest.mark.parametrize("conflict", ["consent", "available_amount"])
@pytest.mark.parametrize("legacy", [False, True], ids=["write", "replay"])
async def test_refund_plan_matches_request_and_available_amount(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    runtime_postgres: TestPostgres,
    conflict: str,
    legacy: bool,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        value = await book(connection, ("-100.00", "30.00", "20.00"), owner=owner)
    original, refund, other = value.facts
    recorded_consents: list[str] = []
    if conflict == "consent":
        category = await create_category(client, "income")
        assert (await change_category(client, refund, category, 1)).status_code == 200
        recorded_consents.append("clear_category")

    choice: dict[str, object] = {
        "operation": "link",
        "original_transaction_id": str(original),
    }
    preview = await refund_preview(client, refund, choice)
    assert preview.status_code == 200
    effects = preview.json()
    digest = effects.pop("preview_digest")
    payload = choice | {"request_id": str(uuid4()), "preview_digest": digest}
    if conflict == "available_amount":
        accepted = await refund_command(client, other, choice)
        assert (await submit_refund(client, other, accepted)).status_code == 200
        updated = (await refund_preview(client, refund, choice)).json()[
            "proposed_original"
        ]
        assert effects["proposed_original"]["revision"] == updated["revision"]
        assert updated["available_amount"] == "80.00"
    assert (await submit_refund(client, refund, payload)).status_code == 409

    parameters = {
        "request": {
            "transaction_id": str(refund),
            "choice": choice,
            "preview_digest": digest,
            "consents": [],
        },
        "effects": effects,
        "historical_original": None,
    }

    async def write_recorded_link() -> UUID:
        async with financial_engine.begin() as connection:
            return await classify(
                connection,
                value,
                refund,
                kind="link_refund",
                changes={
                    "kind": "refund",
                    "refund_of_transaction_id": original,
                    "category_id": None,
                    "category_origin": "none",
                },
                parameters=parameters,
                consents=recorded_consents,
            )

    if legacy:
        result = runtime_postgres.alembic("downgrade", "0020")
        assert result.returncode == 0, result.stderr
        try:
            payload["request_id"] = str(await write_recorded_link())
        finally:
            result = runtime_postgres.alembic("upgrade", "head")
            assert result.returncode == 0, result.stderr
        assert (await submit_refund(client, refund, payload)).status_code == 409
        if conflict == "available_amount":
            unlink = await refund_command(client, other, {"operation": "unlink"})
            assert (await submit_refund(client, other, unlink)).status_code == 200
            assert (await submit_refund(client, refund, payload)).status_code == 409
    else:
        before = await client.get(f"{TRANSACTIONS}/{refund}")
        audit = text(
            "SELECT id FROM financial_action_transactions "
            "WHERE user_id=:owner AND transaction_id=:refund ORDER BY id"
        )
        async with financial_engine.connect() as connection:
            args = {"owner": owner, "refund": refund}
            audit_before = (await connection.scalars(audit, args)).all()
            with pytest.raises(DBAPIError) as error:
                await write_recorded_link()
            assert getattr(error.value.orig, "sqlstate", None) == "23514"
            assert (await connection.scalars(audit, args)).all() == audit_before
        assert (await client.get(f"{TRANSACTIONS}/{refund}")).json() == before.json()


@pytest.mark.parametrize("operation", ["link", "confirm_unlinked"])
async def test_replay_of_legacy_refund_with_conflicting_category_returns_409(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    runtime_postgres: TestPostgres,
    operation: str,
) -> None:
    client, other_client = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, "expense")
    async with financial_engine.begin() as connection:
        value = await book(connection, ("-100.00", "30.00"), owner=owner)
        original, refund = value.facts
        if operation == "confirm_unlinked":
            await classify(connection, value, refund)
    choice: dict[str, object] = {"operation": operation}
    changes: dict[str, object] = {"kind": "refund"}
    accepted: dict[str, bool] = {}
    if operation == "link":
        choice["original_transaction_id"] = str(original)
        changes["refund_of_transaction_id"] = original
    else:
        choice["category_id"] = category
        accepted = {"unlinked_refund": True, "unverified_limit": True}
        changes["category_origin"] = "manual"
    payload = await refund_command(client, refund, choice, **accepted)
    kind = "link_refund" if operation == "link" else "confirm_unlinked_refund"
    assert runtime_postgres.alembic("downgrade", "0019").returncode == 0
    try:
        async with financial_engine.begin() as connection:
            parameters = await refund_parameters(connection, refund, kind, changes)
            parameters["request"] = {
                "transaction_id": str(refund),
                "choice": choice,
                "preview_digest": payload["preview_digest"],
                "consents": sorted(accepted),
            }
            effects = parameters["effects"]
            assert isinstance(effects, dict)
            effects["after"]["category_id"] = category
            action_id = await classify(
                connection,
                value,
                refund,
                kind=kind,
                changes=changes,
                parameters=parameters,
                consents=sorted(accepted),
            )
    finally:
        result = runtime_postgres.alembic("upgrade", "head")
        assert result.returncode == 0, result.stderr

    payload["request_id"] = str(action_id)
    current = await client.get(f"{TRANSACTIONS}/{refund}")
    assert current.status_code == 200 and current.json()["category_id"] is None
    response = await submit_refund(client, refund, payload)
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "conflict"
    )
    assert (await submit_refund(other_client, refund, payload)).status_code == 404
    assert (await client.get(f"{TRANSACTIONS}/{refund}")).json() == current.json()


async def test_linked_refunds_use_their_own_period_and_exact_limit(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    expense_category = await create_category(client, "expense")
    income_category = await create_category(client, "income")
    async with financial_engine.begin() as connection:
        purchase = await book(connection, owner=owner, occurred_on="2026-01-31")
        returns = await book(
            connection,
            ("30.00", "70.00", "0.01"),
            owner=owner,
            occurred_on="2026-02-01",
        )
        history = await confirmation(
            connection, returns, start="2026-02-01", end="2026-02-01"
        )
        balance = await confirmation(
            connection, returns, balance=True, start="2026-01-31"
        )
    async with financial_engine.begin() as connection:
        await archive_account(connection, returns)
    original = purchase.facts[0]
    first, second, excess = returns.facts
    assert (
        await change_category(client, original, expense_category, 1)
    ).status_code == 200
    assert (await change_category(client, first, income_category, 1)).status_code == 200
    assert (
        await client.post(
            f"{CATEGORIES}/{expense_category}/archive", headers=write_headers(client)
        )
    ).status_code == 200

    choice: dict[str, object] = {
        "operation": "link",
        "original_transaction_id": str(original),
    }
    preview = await refund_preview(client, first, choice)
    assert preview.status_code == 200
    assert preview.headers["cache-control"] == "no-store"
    assert preview.json()["proposed_original"]["available_amount"] == "100.00"
    assert preview.json()["required_consents"] == ["clear_category"]
    command = await refund_command(client, first, choice)
    assert (await submit_refund(client, first, command)).status_code == 409
    result = await submit_refund(client, first, command | {"clear_category": True})
    assert result.status_code == 200
    assert result.json() == {
        "id": str(first),
        "revision": 3,
        "kind": "refund",
        "refund_of_transaction_id": str(original),
        "category_id": expense_category,
        "category_origin": "inherited",
        "categorization_rule_id": None,
        "refund_warning": None,
    }
    limit = await refund_preview(client, second, choice)
    assert limit.json()["proposed_original"]["available_amount"] == "70.00"
    assert (
        await submit_refund(
            client, second, await refund_command(client, second, choice)
        )
    ).status_code == 200
    assert (
        await submit_refund(client, first, command | {"clear_category": True})
    ).json() == result.json()
    assert (await refund_preview(client, excess, choice)).status_code == 409
    assert (
        await change_kind(client, original, "unclassified", 2, clear_category=True)
    ).status_code == 409

    january = await client.get(
        TRANSACTIONS, params={"start_date": "2026-01-01", "end_date": "2026-02-01"}
    )
    assert [(item["id"], item["amount"]) for item in january.json()["items"]] == [
        (str(original), "-100.00")
    ]
    filters = {
        "start_date": "2026-02-01",
        "end_date": "2026-03-01",
        "kind": "refund",
        "account_id": str(returns.account),
        "category_id": expense_category,
        "limit": "1",
    }
    february = await client.get(TRANSACTIONS, params=filters)
    assert february.status_code == 200
    cursor = february.json()["next_cursor"]
    assert isinstance(cursor, str) and cursor
    continuation = filters | {"cursor": cursor}
    last = await client.get(TRANSACTIONS, params=continuation)
    assert last.status_code == 200
    assert last.json()["next_cursor"] is None
    amounts = {first: "30.00", second: "70.00"}
    for page, fact in zip((february, last), sorted(amounts, reverse=True), strict=True):
        assert [(item["id"], item["amount"]) for item in page.json()["items"]] == [
            (str(fact), amounts[fact])
        ]
    income = await client.get(
        TRANSACTIONS, params={"account_id": str(returns.account), "kind": "income"}
    )
    assert income.status_code == 200
    assert [item["id"] for item in income.json()["items"]] == [str(excess)]

    assert (await change_category(client, original, None, 2)).status_code == 200
    assert (await client.get(f"{TRANSACTIONS}/{first}")).json()["category_id"] is None
    after_clear = await client.get(TRANSACTIONS, params=continuation)
    assert after_clear.status_code == 200
    assert after_clear.json() == {"items": [], "next_cursor": None}
    assert (
        await submit_refund(client, first, command | {"clear_category": True})
    ).json() == result.json()
    async with financial_engine.connect() as connection:
        invariants = await connection.execute(
            text(
                "SELECT a.facts_version,h.revocation_action_id,b.revocation_action_id "
                "FROM accounts a JOIN history_confirmations h ON h.account_id=a.id "
                "JOIN balance_confirmations b ON b.account_id=a.id WHERE h.id=:history AND b.id=:balance"
            ),
            {"history": history, "balance": balance},
        )
        assert invariants.one() == (3, None, None)


@pytest.mark.parametrize(
    ("original_amounts", "refund_amount", "category_kind"),
    [
        (("-75.00", "-100.00"), "60.00", "expense"),
        (("75.00", "100.00"), "-60.00", "income"),
    ],
    ids=["purchase_refund", "income_refund"],
)
async def test_refund_replacement_unlink_and_historical_limit(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    original_amounts: tuple[str, ...],
    refund_amount: str,
    category_kind: str,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, category_kind)
    wrong_category = await create_category(
        client, "income" if category_kind == "expense" else "expense"
    )
    async with financial_engine.begin() as connection:
        originals = await book(connection, original_amounts, owner=owner)
        returns = await book(connection, (refund_amount, refund_amount), owner=owner)
    first, second = originals.facts
    refund, competing = returns.facts
    link: dict[str, object] = {
        "operation": "link",
        "original_transaction_id": str(first),
    }
    initial = await submit_refund(
        client, refund, await refund_command(client, refund, link)
    )
    assert initial.status_code == 200
    replace = link | {"original_transaction_id": str(second)}
    replaced = await submit_refund(
        client, refund, await refund_command(client, refund, replace)
    )
    assert replaced.status_code == 200
    assert replaced.json()["refund_of_transaction_id"] == str(second)
    unlink: dict[str, object] = {"operation": "unlink"}
    unlinked = await submit_refund(
        client, refund, await refund_command(client, refund, unlink)
    )
    assert unlinked.status_code == 200
    assert unlinked.json()["kind"] == "unclassified"
    assert unlinked.json()["refund_of_transaction_id"] is None

    confirm: dict[str, object] = {
        "operation": "confirm_unlinked",
        "category_id": category,
    }
    assert (
        await refund_preview(client, refund, confirm | {"category_id": wrong_category})
    ).status_code == 409
    preview = await refund_preview(client, refund, confirm)
    assert preview.json()["after"]["refund_warning"] == "unverified_limit"
    assert preview.json()["required_consents"] == [
        "unlinked_refund",
        "unverified_limit",
    ]
    consent = {"unlinked_refund": True, "unverified_limit": True}
    command = await refund_command(client, refund, confirm, **consent)
    assert (
        await submit_refund(client, refund, command | {"unverified_limit": False})
    ).status_code == 422

    competitor = await submit_refund(
        client, competing, await refund_command(client, competing, replace)
    )
    assert competitor.status_code == 200
    assert (await refund_preview(client, refund, confirm)).status_code == 409
    assert (await submit_refund(client, refund, command)).status_code == 409
    assert (
        await submit_refund(
            client, competing, await refund_command(client, competing, unlink)
        )
    ).status_code == 200
    result = await submit_refund(client, refund, command)
    assert result.status_code == 200
    assert result.json()["category_origin"] == "manual"
    assert (await client.get(f"{TRANSACTIONS}/{refund}")).json()[
        "refund_warning"
    ] == "unverified_limit"
    async with financial_engine.connect() as connection:
        evidence = await connection.execute(
            text(
                "SELECT a.action_type, a.details->'accepted_plan'->'consents', "
                "i.before_state->>'kind', i.after_state->>'kind', "
                "a.details->'accepted_plan'->'parameters'->'historical_original'->>'id' "
                "FROM financial_actions a JOIN financial_action_transactions i ON i.action_id=a.id "
                "WHERE a.request_id=:request_id"
            ),
            {"request_id": UUID(str(command["request_id"]))},
        )
        assert evidence.one() == (
            "confirm_unlinked_refund",
            list(consent),
            "unclassified",
            "refund",
            str(second),
        )
    revoked = await submit_refund(
        client, refund, await refund_command(client, refund, unlink)
    )
    assert revoked.status_code == 200
    assert revoked.json()["kind"] == "unclassified"
    assert revoked.json()["category_id"] is None
    assert revoked.json()["category_origin"] == "none"
    assert (await submit_refund(client, refund, command)).json() == result.json()
    assert (
        await submit_refund(client, refund, command | {"category_id": None})
    ).status_code == 409
    without_category = confirm | {"category_id": None}
    assert (
        await submit_refund(
            client,
            refund,
            await refund_command(client, refund, without_category, **consent),
        )
    ).json()["category_origin"] == "manual"

    revoked = await submit_refund(
        client, refund, await refund_command(client, refund, unlink)
    )
    assert revoked.status_code == 200
    ordinary_kind = "income" if category_kind == "expense" else "expense"
    account_filter = {"account_id": str(returns.account)}
    unclassified = await client.get(
        TRANSACTIONS, params=account_filter | {"kind": "unclassified"}
    )
    assert unclassified.status_code == 200
    assert str(refund) in {item["id"] for item in unclassified.json()["items"]}
    ordinary_filter = account_filter | {"kind": ordinary_kind}
    before = await client.get(TRANSACTIONS, params=ordinary_filter)
    assert before.status_code == 200
    assert before.json()["items"] == []

    classified = await change_kind(
        client, refund, ordinary_kind, revoked.json()["revision"]
    )
    assert classified.status_code == 200
    after = await client.get(TRANSACTIONS, params=ordinary_filter)
    assert after.status_code == 200
    assert [item["id"] for item in after.json()["items"]] == [str(refund)]
    assert (await refund_preview(client, refund, confirm)).status_code == 409
    assert (
        await submit_refund(client, refund, command | {"request_id": str(uuid4())})
    ).status_code == 409
    assert (await client.get(f"{TRANSACTIONS}/{refund}")).json()[
        "kind"
    ] == ordinary_kind


async def test_refund_preview_and_confirmation_hide_inaccessible_ids(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    foreign_owner = UUID((await other.get(f"{AUTH}/me")).json()["id"])
    category = await create_category(client, "expense")
    foreign_category = await create_category(other, "expense")
    async with financial_engine.begin() as connection:
        own = await book(connection, ("-100.00", "30.00"), owner=owner)
        foreign = await book(connection, ("-100.00", "30.00"), owner=foreign_owner)
        cancelled = await book(connection, ("-100.00", "30.00"), owner=owner)
        original, refund = own.facts
        await classify(connection, own, refund)
    async with financial_engine.begin() as connection:
        await cancel(connection, cancelled)
        facts = own.facts + foreign.facts + cancelled.facts
        before = {fact: await snapshot(connection, fact) for fact in facts}

    link: dict[str, object] = {
        "operation": "link",
        "original_transaction_id": str(original),
    }
    unlinked: dict[str, object] = {
        "operation": "confirm_unlinked",
        "category_id": category,
    }
    link_command = await refund_command(client, refund, link)
    unlinked_command = await refund_command(
        client, refund, unlinked, unlinked_refund=True, unverified_limit=True
    )
    missing = await refund_preview(client, uuid4(), link)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    for field, inaccessible_ids in (
        (None, (foreign.facts[1], cancelled.facts[1], uuid4())),
        ("original_transaction_id", (foreign.facts[0], cancelled.facts[0], uuid4())),
        ("category_id", (UUID(foreign_category), uuid4())),
    ):
        choice, command = (
            (unlinked, unlinked_command)
            if field == "category_id"
            else (link, link_command)
        )
        for inaccessible_id in inaccessible_ids:
            target = inaccessible_id if field is None else refund
            changes = {} if field is None else {field: str(inaccessible_id)}
            for response in (
                await refund_preview(client, target, choice | changes),
                await submit_refund(client, target, command | changes),
            ):
                assert response.status_code == 404
                assert response.json() == missing.json()
                assert response.headers["cache-control"] == "no-store"

    async with financial_engine.connect() as connection:
        assert {fact: await snapshot(connection, fact) for fact in facts} == before
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_actions "
                    "WHERE request_id IN (:link, :unlinked)"
                ),
                {
                    "link": UUID(str(link_command["request_id"])),
                    "unlinked": UUID(str(unlinked_command["request_id"])),
                },
            )
            == 0
        )


async def test_refund_rejects_stale_plan_and_concurrent_limit(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        purchase = await book(connection, owner=owner)
        returns = await book(connection, ("60.00", "60.00"), owner=owner)
        future = await book(connection, owner=owner, occurred_on="2026-10-02")
    first, second = returns.facts
    original = purchase.facts[0]
    choice: dict[str, object] = {
        "operation": "link",
        "original_transaction_id": str(original),
    }
    for candidate in (first, second, future.facts[0]):
        assert (
            await refund_preview(
                client, first, choice | {"original_transaction_id": str(candidate)}
            )
        ).status_code == 409
    denied = await client.post(
        f"{TRANSACTIONS}/{first}/refund-change/preview",
        headers={"Origin": ORIGIN},
        json=choice,
    )
    assert denied.status_code == 403
    stale = await refund_command(client, first, choice)
    category = await create_category(client, "expense")
    assert (await change_category(client, original, category, 1)).status_code == 200
    assert (await submit_refund(client, first, stale)).status_code == 409
    commands = [
        await refund_command(client, fact_id, choice) for fact_id in returns.facts
    ]
    responses = await asyncio.gather(
        submit_refund(client, first, commands[0]),
        submit_refund(client, second, commands[1]),
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(
        response.json()["id"] for response in responses if response.status_code == 200
    )
    assert (
        await refund_preview(
            client, original, choice | {"original_transaction_id": winner}
        )
    ).status_code == 409
    page = await client.get(TRANSACTIONS, params={"kind": "refund"})
    assert [item["id"] for item in page.json()["items"]] == [winner]


async def test_refund_late_failure_rolls_back_the_link_and_audit(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        value = await book(connection, ("-100.00", "30.00"), owner=owner)
        original, refund = value.facts
        before = await snapshot(connection, refund)
    choice: dict[str, object] = {
        "operation": "link",
        "original_transaction_id": str(original),
    }
    payload = await refund_command(client, refund, choice)
    record_change = TransactionRepository._record_change
    flushed: list[UUID] = []

    async def write_bad_audit(
        self: TransactionRepository,
        fact: Transaction,
        before_state: TransactionState,
        *,
        action_id: UUID,
    ) -> TransactionState:
        invalid = before_state.model_copy(update={"revision": 99})
        result = await record_change(self, fact, invalid, action_id=action_id)
        flushed.append(fact.id)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(TransactionRepository, "_record_change", write_bad_audit)
        assert (await submit_refund(client, refund, payload)).status_code == 500
    assert flushed == [refund]
    async with financial_engine.connect() as connection:
        assert await snapshot(connection, refund) == before
        assert (
            await connection.scalar(
                text("SELECT id FROM financial_actions WHERE request_id=:request_id"),
                {"request_id": UUID(str(payload["request_id"]))},
            )
            is None
        )
    assert (await submit_refund(client, refund, payload)).status_code == 200


async def test_transaction_cursor_continues_ties_and_binds_scope(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        value = await book(connection, ("-10.00",) * 3, owner=owner)
    expected = [str(identity) for identity in sorted(value.facts, reverse=True)]
    filters = {"start_date": "2026-10-01", "account_id": str(value.account)}
    response = await client.get(TRANSACTIONS, params=filters | {"limit": "1"})
    assert response.status_code == 200
    page = response.json()
    assert [item["id"] for item in page["items"]] == expected[:1]
    cursor = page["next_cursor"]
    assert isinstance(cursor, str) and cursor

    continued = await client.get(
        TRANSACTIONS,
        params=filters
        | {"account_id": str(value.account).upper(), "cursor": cursor, "limit": "100"},
    )
    assert continued.status_code == 200
    page = continued.json()
    assert [item["id"] for item in page["items"]] == expected[1:]
    assert page["next_cursor"] is None

    malformed = await client.get(TRANSACTIONS, params={"cursor": "malformed"})
    assert malformed.status_code == 422
    assert malformed.json()["error"]["code"] == "invalid_cursor"
    for caller, scope in (
        (client, filters | {"start_date": "2026-10-02"}),
        (client, filters | {"kind": "expense"}),
        (client, {}),
        (other, filters),
    ):
        response = await caller.get(TRANSACTIONS, params=scope | {"cursor": cursor})
        assert response.status_code == 422
        assert response.json() == malformed.json()
