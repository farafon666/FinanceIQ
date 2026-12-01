"""Verify the Accounts HTTP contract with real sessions and PostgreSQL."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.main import create_app
from financeiq.modules.accounts.models import Account
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from tests.support.financial import archive_account, book, confirmation, transfer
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


async def _change(
    client: httpx.AsyncClient, method: str, path: str, payload: dict[str, str]
) -> httpx.Response:
    return await client.request(
        method, path, json=payload, headers={CSRF_HEADER: client.cookies[CSRF_COOKIE]}
    )


async def _account_history(engine: AsyncEngine, owner: UUID) -> dict[str, object]:
    async with engine.connect() as connection:
        return {
            table: (
                await connection.scalars(
                    text(
                        f"SELECT to_jsonb(row) FROM {table} AS row WHERE user_id=:owner ORDER BY id"
                    ),
                    {"owner": owner},
                )
            ).all()
            for table in (
                "transactions",
                "transfer_links",
                "import_account_mappings",
                "import_attempts",
                "import_movements",
                "import_rows",
                "balance_confirmations",
                "history_confirmations",
            )
        }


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


async def test_account_lifecycle_preserves_history_and_replays_original_result(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = account_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        source = await book(connection, owner=owner)
        destination = await book(connection, ("100.00",), owner=owner)
        await transfer(connection, source, source.facts[0], destination.facts[0])
        await confirmation(connection, source, balance=True)
        await confirmation(connection, source)
        version_before = await connection.scalar(
            select(Account.facts_version).where(Account.id == source.account)
        )

    history = await _account_history(financial_engine, owner)
    path = f"{ACCOUNTS}/{source.account}"
    original = (await client.get(path)).json()
    renamed = await _change(client, "PATCH", path, {"name": "\u2003Карта  № 1\t"})
    assert renamed.status_code == 200
    assert renamed.json() == original | {"name": "Карта  № 1"}
    assert await _account_history(financial_engine, owner) == history

    archive = {"request_id": str(uuid4())}
    restore = {"request_id": str(uuid4())}
    response = await _change(client, "POST", f"{path}/restore", restore)
    assert response.status_code == 409
    archived = await _change(client, "POST", f"{path}/archive", archive)
    assert archived.status_code == 200
    assert archived.headers["cache-control"] == "no-store"
    result = archived.json()
    assert set(result) == {"account_id", "archived_at"}
    assert result["account_id"] == str(source.account)
    archive_time = result["archived_at"]
    assert archive_time.endswith("Z")
    assert datetime.fromisoformat(archive_time) >= datetime.fromisoformat(
        original["created_at"]
    )

    renamed = await _change(client, "PATCH", path, {"name": "Synthetic"})
    assert renamed.status_code == 200
    assert renamed.json() == original | {"archived_at": archive_time}
    assert renamed.json() in (await client.get(ACCOUNTS)).json()["items"]
    assert await _account_history(financial_engine, owner) == history

    for conflicting_path, payload in (
        (f"{path}/archive", {"request_id": str(uuid4())}),
        (f"{path}/restore", archive),
        (f"{ACCOUNTS}/{destination.account}/archive", archive),
        (f"{path}/restore", {"request_id": str(source.action)}),
    ):
        response = await _change(client, "POST", conflicting_path, payload)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "conflict"
        assert response.headers["cache-control"] == "no-store"

    restored = await _change(client, "POST", f"{path}/restore", restore)
    assert restored.status_code == 200
    assert restored.json() == {"account_id": str(source.account), "archived_at": None}
    replay = await _change(client, "POST", f"{path}/archive", archive)
    assert replay.status_code == 200
    assert replay.json() == result
    replay = await _change(client, "POST", f"{path}/restore", restore)
    assert replay.status_code == 200
    assert replay.json() == restored.json()
    assert (await client.get(path)).json() == original
    assert await _account_history(financial_engine, owner) == history

    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                select(Account.facts_version).where(Account.id == source.account)
            )
            == version_before
        )
        actions = (
            (
                await connection.execute(
                    text("""
                    SELECT request_id, plan_version, schema_version, plan_digest, details
                    FROM financial_actions
                    WHERE user_id=:owner AND account_id=:account
                      AND action_type IN ('archive_account', 'restore_account')
                    ORDER BY created_at, id
                    """),
                    {"owner": owner, "account": source.account},
                )
            )
            .mappings()
            .all()
        )
    assert [str(action["request_id"]) for action in actions] == [
        archive["request_id"],
        restore["request_id"],
    ]
    for action, action_type, before, after in (
        (actions[0], "archive_account", None, archive_time),
        (actions[1], "restore_account", archive_time, None),
    ):
        plan = action["details"]["accepted_plan"]
        assert plan["user_id"] == str(owner)
        assert plan["account_id"] == str(source.account)
        assert plan["action_type"] == action_type
        assert set(plan["parameters"]) == {"before_archived_at", "after_archived_at"}
        saved_before = plan["parameters"]["before_archived_at"]
        saved_after = plan["parameters"]["after_archived_at"]
        assert (datetime.fromisoformat(saved_before) if saved_before else None) == (
            datetime.fromisoformat(before) if before else None
        )
        assert (datetime.fromisoformat(saved_after) if saved_after else None) == (
            datetime.fromisoformat(after) if after else None
        )
        assert action["details"]["result"] == {
            "account_id": str(source.account),
            "archived_at": saved_after,
        }
        digest_payload = plan | {
            "plan_version": 1,
            "schema_version": 1,
            "parameters": {
                "before_archived_at": datetime.fromisoformat(before)
                .astimezone(UTC)
                .isoformat()
                if before
                else None
            },
        }
        assert action["plan_version"] == action["schema_version"] == 1
        assert (
            action["plan_digest"]
            == sha256(
                json.dumps(
                    digest_payload, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).digest()
        )


async def test_account_changes_hide_foreign_resources(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    owner, other = account_clients
    created = await _create(owner, "Private account")
    account = created.headers["location"]
    absent = f"{ACCOUNTS}/{uuid4()}"
    other_account = (await _create(other, "Other account")).headers["location"]
    payload = {"request_id": str(uuid4())}
    assert (
        await _change(other, "POST", f"{other_account}/archive", payload)
    ).status_code == 200
    for method, suffix, body in (
        ("PATCH", "", {"name": "Changed"}),
        ("POST", "/archive", payload),
        ("POST", "/restore", payload),
    ):
        foreign = await _change(other, method, f"{account}{suffix}", body)
        missing = await _change(other, method, f"{absent}{suffix}", body)
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json()
        assert (
            foreign.headers["cache-control"]
            == missing.headers["cache-control"]
            == "no-store"
        )
    assert (await owner.get(account)).json() == created.json()
    assert (
        await _change(owner, "POST", f"{account}/archive", payload)
    ).status_code == 200


@pytest.mark.parametrize("same_request", [True, False])
async def test_parallel_account_archive_is_serialized(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    same_request: bool,
) -> None:
    client, _ = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    request_id = str(uuid4())
    first, second = await asyncio.gather(
        _change(client, "POST", f"{account}/archive", {"request_id": request_id}),
        _change(
            client,
            "POST",
            f"{account}/archive",
            {"request_id": request_id if same_request else str(uuid4())},
        ),
    )
    if same_request:
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
    else:
        assert sorted((first.status_code, second.status_code)) == [200, 409]
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_actions WHERE action_type='archive_account'"
                )
            )
            == 1
        )


@pytest.mark.parametrize("action", ["archive", "restore"])
async def test_account_transition_and_evidence_roll_back_on_commit_failure(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    financial_migrator: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    action: str,
) -> None:
    client, _ = account_clients
    created = await _create(client, "Synthetic")
    path = created.headers["location"]
    if action == "restore":
        archived = await _change(
            client, "POST", f"{path}/archive", {"request_id": str(uuid4())}
        )
        assert archived.status_code == 200
    original = (await client.get(path)).json()
    async with financial_migrator.begin() as connection:
        await connection.execute(
            text("""
            CREATE FUNCTION account_test_commit_failure() RETURNS trigger
            LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'private-account-transition-marker'; END $$
            """)
        )
        await connection.execute(
            text("""
            CREATE CONSTRAINT TRIGGER account_test_commit_failure
            AFTER UPDATE ON accounts DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION account_test_commit_failure()
            """)
        )
    request_id = uuid4()
    try:
        with caplog.at_level("DEBUG"):
            failed = await _change(
                client, "POST", f"{path}/{action}", {"request_id": str(request_id)}
            )
        assert failed.status_code == 500
        assert failed.json()["error"]["code"] == "internal_error"
        assert failed.headers["cache-control"] == "no-store"
        assert "database_error" in caplog.text
        assert "private-account-transition-marker" not in failed.text + caplog.text
        assert str(request_id) not in failed.text + caplog.text
        assert (await client.get(path)).json() == original
        async with financial_engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM financial_actions WHERE request_id=:id"),
                    {"id": request_id},
                )
                == 0
            )
    finally:
        async with financial_migrator.begin() as connection:
            await connection.execute(
                text("DROP TRIGGER account_test_commit_failure ON accounts")
            )
            await connection.execute(
                text("DROP FUNCTION account_test_commit_failure()")
            )
    retry = await _change(
        client, "POST", f"{path}/{action}", {"request_id": str(request_id)}
    )
    assert retry.status_code == 200
