"""Exercise transaction reads with real sessions and PostgreSQL runtime grants."""

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from financeiq.db.errors import DatabaseError
from financeiq.db.financial_actions import FinancialActionTransaction
from financeiq.db.session import create_session_factory
from financeiq.main import create_app
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from financeiq.modules.transactions.models import Transaction
from financeiq.modules.transactions.repository import TransactionRepository
from financeiq.modules.transactions.service import set_transaction_category
from financeiq.shared.financial_evidence import TransactionState
from tests.support.financial import (
    archive_account,
    book,
    cancel,
    classify,
    confirmation,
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
        value = await book(connection, ("10.00", "20.00", "30.00"), owner=owner)
        for fact in value.facts[:2]:
            await classify(
                connection,
                value,
                fact,
                kind="set_category",
                changes={
                    "category_id": UUID(category),
                    "category_origin": "rule",
                    "categorization_rule_id": UUID(rule.json()["id"]),
                },
            )
    first, second, empty = value.facts
    original = (await client.get(f"{TRANSACTIONS}/{first}")).json()
    assert original["category_origin"] == "rule"
    assert original["categorization_rule_id"] == rule.json()["id"]
    manual = await change_category(client, first, category, 2)
    assert manual.status_code == 200
    assert manual.json()["category_origin"] == "manual"
    assert manual.json()["categorization_rule_id"] is None

    archived = await client.post(
        f"{CATEGORIES}/{category}/archive", headers=write_headers(client)
    )
    assert archived.status_code == 200
    for rejected in (
        await change_category(client, second, category, 2),
        await change_category(client, empty, category, 1),
    ):
        assert rejected.status_code == 409
    assert (await client.get(f"{TRANSACTIONS}/{second}")).json()[
        "category_origin"
    ] == "rule"
    for fact, revision in ((second, 2), (empty, 1)):
        cleared = await change_category(client, fact, None, revision)
        assert cleared.status_code == 200
        assert cleared.json() == {
            "id": str(fact),
            "category_id": None,
            "category_origin": "manual",
            "categorization_rule_id": None,
            "revision": revision + 1,
        }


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
        (positive, income, 2),
        (negative, expense, 2),
    ):
        response = await change_category(client, fact, category, revision)
        assert response.status_code == 409
    for fact, category in ((positive, expense), (negative, income)):
        response = await change_category(client, fact, category, 2)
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
            await wait_for_category_writer(holder, pending)
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == (409 if archive_first else 200)
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    written_view = (await client.get(f"{TRANSACTIONS}/{fact}")).json()
    assert written_view["category_id"] == (None if archive_first else category)
    assert written_view["revision"] == (1 if archive_first else 2)


async def wait_for_category_writer(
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


async def test_deferred_category_audit_failure_rolls_back_the_whole_command(
    transaction_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = transaction_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    category = UUID(await create_category(client, "expense"))
    async with financial_engine.begin() as connection:
        value = await book(connection, ("-100.00", "-25.00"), owner=owner)
        fact_id, unrelated_id = value.facts
        before = await snapshot(connection, fact_id)
    request_id = uuid4()
    write = TransactionRepository.write_manual_category
    flushed = False

    async with create_session_factory(financial_engine)() as session:

        async def add_unplanned_audit(
            self: TransactionRepository,
            fact: Transaction,
            *,
            category_id: UUID | None,
            action_id: UUID,
        ) -> TransactionState:
            nonlocal flushed
            after = await write(
                self, fact, category_id=category_id, action_id=action_id
            )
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
            TransactionRepository, "write_manual_category", add_unplanned_audit
        )
        with pytest.raises(DatabaseError):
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
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_action_transactions WHERE user_id=:id"
                ),
                {"id": owner},
            )
            == 2
        )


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
