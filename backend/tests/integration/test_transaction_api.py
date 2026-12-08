"""Exercise transaction reads with real sessions and PostgreSQL runtime grants."""

from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.main import create_app
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from tests.support.financial import archive_account, book, cancel, classify
from tests.support.postgres import TestPostgres

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

AUTH = "/api/v1/auth"
TRANSACTIONS = "/api/v1/transactions"
CATEGORIES = "/api/v1/categories"
ORIGIN = "https://test"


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
