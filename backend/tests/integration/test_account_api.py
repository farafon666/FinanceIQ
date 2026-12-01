"""Verify the Accounts HTTP contract with real sessions and PostgreSQL."""

from collections.abc import AsyncIterator
from datetime import datetime
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.main import create_app
from financeiq.modules.accounts.models import Account
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from tests.support.financial import archive_account, book
from tests.support.postgres import TestPostgres

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

ACCOUNTS = "/api/v1/accounts"
AUTH = "/api/v1/auth"
ORIGIN = "https://test"


@pytest_asyncio.fixture
async def account_clients(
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
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 12345)),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
        ) as first,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.0.2.2", 12345)),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
        ) as second,
    ):
        for label, client in (("first", first), ("second", second)):
            credentials = {
                "email": f"{label}@example.org",
                "password": "Synthetic account test password",
            }
            response = await client.post(
                f"{AUTH}/register", json=credentials | {"timezone": "UTC"}
            )
            assert response.status_code == 201, response.text
            response = await client.post(f"{AUTH}/login", json=credentials)
            assert response.status_code == 204, response.text
        yield first, second


async def _create(client: httpx.AsyncClient, name: str) -> httpx.Response:
    return await client.post(
        ACCOUNTS,
        json={"name": name},
        headers={CSRF_HEADER: client.cookies[CSRF_COOKIE]},
    )


async def test_accounts_create_list_and_read_only_for_owner(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    first, second = account_clients
    response = await first.get(ACCOUNTS)
    assert response.status_code == 200
    assert response.json() == {"items": []}

    display_name = "Карта  № 1"
    response = await _create(first, f"\u2003{display_name}\t")
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    created = response.json()
    assert set(created) == {"id", "name", "currency_code", "created_at", "archived_at"}
    assert created["name"] == display_name
    assert created["currency_code"] == "RUB"
    assert created["archived_at"] is None
    assert created["created_at"].endswith("Z")
    created_at = datetime.fromisoformat(created["created_at"])

    location = f"{ACCOUNTS}/{created['id']}"
    assert response.headers["location"] == location
    response = await first.get(location)
    assert response.status_code == 200
    assert response.json() == created
    assert response.headers["cache-control"] == "no-store"

    duplicate = await _create(first, display_name)
    assert duplicate.status_code == 201
    assert duplicate.json()["id"] != created["id"]
    assert duplicate.json()["name"] == display_name

    me = await first.get(f"{AUTH}/me")
    assert me.status_code == 200
    owner = UUID(me.json()["id"])
    async with financial_engine.begin() as connection:
        db_created_at = await connection.scalar(
            select(Account.created_at).where(Account.id == UUID(created["id"]))
        )
        archived = await book(connection, owner=owner, accept=False)
        await archive_account(connection, archived)
    assert db_created_at == created_at

    for name in ("Я", "💳" * 100):
        response = await _create(second, f" {name} ")
        assert response.status_code == 201
        assert response.json()["name"] == name
    response = await first.get(ACCOUNTS)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    items = response.json()["items"]
    assert [item["id"] for item in items] == sorted(
        (created["id"], duplicate.json()["id"], str(archived.account))
    )
    archive_path = f"{ACCOUNTS}/{archived.account}"
    archive_detail = await first.get(archive_path)
    assert archive_detail.status_code == 200
    assert archive_detail.json() in items
    assert archive_detail.json()["archived_at"].endswith("Z")

    second_list = await second.get(ACCOUNTS)
    assert second_list.status_code == 200
    assert {item["name"] for item in second_list.json()["items"]} == {"Я", "💳" * 100}
    for path in (location, archive_path):
        foreign = await second.get(path)
        absent = await second.get(f"{ACCOUNTS}/{uuid4()}")
        assert foreign.status_code == absent.status_code == 404
        assert (
            foreign.json()
            == absent.json()
            == {"error": {"code": "not_found", "message": "Ресурс не найден."}}
        )
        assert (
            foreign.headers["cache-control"]
            == absent.headers["cache-control"]
            == "no-store"
        )


async def test_create_account_rolls_back_on_commit_failure(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_migrator: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = account_clients
    async with financial_migrator.begin() as connection:
        await connection.execute(
            text("""
                CREATE FUNCTION account_test_commit_failure() RETURNS trigger
                LANGUAGE plpgsql
                AS $$ BEGIN RAISE EXCEPTION 'private-account-commit-marker'; END $$
                """)
        )
        await connection.execute(
            text("""
                CREATE CONSTRAINT TRIGGER account_test_commit_failure
                AFTER INSERT ON accounts DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION account_test_commit_failure()
                """)
        )
    try:
        name = "private-account-name-marker"
        with caplog.at_level("DEBUG"):
            failed = await _create(client, name)
        assert failed.status_code == 500
        assert failed.json()["error"]["code"] == "internal_error"
        assert failed.headers["cache-control"] == "no-store"
        assert "location" not in failed.headers
        assert "database_error" in caplog.text
        assert name not in failed.text + caplog.text
        assert "private-account-commit-marker" not in failed.text + caplog.text
        response = await client.get(ACCOUNTS)
        assert response.status_code == 200
        assert response.json() == {"items": []}
    finally:
        async with financial_migrator.begin() as connection:
            await connection.execute(
                text("DROP TRIGGER account_test_commit_failure ON accounts")
            )
            await connection.execute(
                text("DROP FUNCTION account_test_commit_failure()")
            )
