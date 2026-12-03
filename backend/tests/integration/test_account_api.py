"""Verify the Accounts HTTP contract with real sessions and PostgreSQL."""

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, date, datetime, tzinfo
from hashlib import sha256
from typing import Self
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from financeiq.db.session import transaction
from financeiq.main import create_app
from financeiq.modules.accounts import service as accounts_service
from financeiq.modules.accounts.models import Account
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from tests.support.financial import (
    archive_account,
    book,
    cancel,
    classify,
    confirmation,
    transfer,
)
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
    client: httpx.AsyncClient, method: str, path: str, payload: Mapping[str, str | bool]
) -> httpx.Response:
    return await client.request(
        method,
        path,
        json=dict(payload),
        headers={CSRF_HEADER: client.cookies[CSRF_COOKIE]},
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


async def _history_payload(
    client: httpx.AsyncClient, path: str, start: str, end: str
) -> dict[str, str | bool]:
    bounds = {"start_date": start, "end_date": end}
    preview = await client.get(f"{path}/preview", params=bounds)
    assert preview.status_code == 200, preview.text
    return bounds | {
        "request_id": str(uuid4()),
        "history_complete": True,
        "observed_facts_digest": preview.json()["observed_facts_digest"],
    }


async def test_history_confirmation_lifecycle_and_owner_scope(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    path = f"{account}/history-confirmations"
    assert (
        await _change(
            client, "POST", f"{account}/archive", {"request_id": str(uuid4())}
        )
    ).status_code == 200
    assert (await client.get(path)).json() == {"items": [], "next_cursor": None}
    payload = await _history_payload(client, path, "2020-11-25", "2020-11-25")
    initial = await _change(client, "POST", path, payload)
    assert initial.status_code == 201, initial.text
    assert initial.headers["cache-control"] == "no-store"
    original = initial.json()
    detail = initial.headers["location"]
    assert detail == f"{path}/{original['confirmation_id']}"
    assert (await client.get(detail)).json() == original | {
        "revoked_at": None,
        "revocation_reason": None,
    }
    assert (
        await _change(client, "POST", path, payload | {"request_id": str(uuid4())})
    ).status_code == 409
    missing = (
        f"{ACCOUNTS}/{uuid4()}/history-confirmations/{original['confirmation_id']}"
    )
    foreign = await other.get(detail)
    assert foreign.status_code == 404
    assert foreign.json() == (await other.get(missing)).json()
    revoke = {"request_id": str(uuid4())}
    assert (await _change(other, "POST", f"{detail}/revoke", revoke)).status_code == 404
    assert (
        await _change(
            client, "POST", f"{detail}/revoke", {"request_id": payload["request_id"]}
        )
    ).status_code == 409
    withdrawn = await _change(client, "POST", f"{detail}/revoke", revoke)
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["revocation_reason"] == "user_revoked"
    assert withdrawn.json()["revoked_at"].endswith("Z")
    assert (await _change(client, "POST", f"{detail}/revoke", revoke)).json() == (
        withdrawn.json()
    )
    assert (
        await _change(client, "POST", f"{detail}/revoke", {"request_id": str(uuid4())})
    ).status_code == 409
    assert (await _change(client, "POST", path, payload)).json() == original
    renewed = await _change(
        client,
        "POST",
        path,
        await _history_payload(client, path, "2020-11-25", "2020-11-25"),
    )
    assert renewed.status_code == 201, renewed.text
    assert renewed.json()["confirmation_id"] != original["confirmation_id"]
    assert (await client.get(detail)).json() == withdrawn.json()


async def test_history_preview_pages_and_fact_changes(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = account_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    bounds = {"start_date": "2020-10-01", "end_date": "2020-10-01"}
    async with financial_engine.begin() as connection:
        source = await book(
            connection, ("-100.00", "-5.25"), owner=owner, occurred_on="2020-10-01"
        )
    path = f"{ACCOUNTS}/{source.account}/history-confirmations"
    preview = f"{path}/preview"
    page_one = await client.get(preview, params=bounds | {"limit": 1})
    assert page_one.status_code == 200, page_one.text
    first = page_one.json()
    assert len(first["items"]) == 1
    cursor = first["next_cursor"]
    assert cursor
    params = bounds | {"limit": 1, "cursor": cursor}
    page_two = await client.get(preview, params=params)
    assert page_two.status_code == 200, page_two.text
    second = page_two.json()
    assert second["next_cursor"] is None
    facts = first["items"] + second["items"]
    assert [fact["id"] for fact in facts] == sorted(
        (str(fact) for fact in source.facts), reverse=True
    )
    assert {fact["amount"] for fact in facts} == {"-100.00", "-5.25"}
    assert {fact["occurred_on"] for fact in facts} == {"2020-10-01"}
    canonical = {
        "account_id": str(source.account),
        "action_type": "confirm_history",
        "user_id": str(owner),
        "plan_version": 1,
        "schema_version": 1,
        **bounds,
        "facts": [
            {
                "transaction_id": fact["id"],
                "occurred_on": fact["occurred_on"],
                "amount": fact["amount"],
                "account_id": str(source.account),
            }
            for fact in facts
        ],
    }
    digest = sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert first["observed_facts_digest"] == second["observed_facts_digest"] == digest
    for denied in (
        await client.get(preview, params=params | {"end_date": "2020-10-02"}),
        await other.get(preview, params=params),
        await client.get(path, params={"cursor": cursor}),
        await client.get(preview, params=params | {"cursor": "!"}),
        await client.get(preview, params=params | {"cursor": ""}),
    ):
        assert denied.status_code == 422
        assert denied.json()["error"]["code"] == "invalid_cursor"
        assert denied.json()["error"]["fields"] == [
            {"location": "query", "path": ["cursor"], "code": "invalid_cursor"}
        ]
    assert (await other.get(preview, params=bounds)).status_code == 404

    async with financial_engine.begin() as connection:
        await classify(connection, source, source.facts[0])
    assert (await client.get(preview, params=params)).json() == second
    async with financial_engine.begin() as connection:
        await book(
            connection, owner=owner, account=source.account, occurred_on="2020-10-02"
        )
    assert (await client.get(preview, params=params)).status_code == 409
    assert (await client.get(preview, params=bounds)).json()[
        "observed_facts_digest"
    ] == digest
    payload: dict[str, str | bool] = {
        **bounds,
        "request_id": str(uuid4()),
        "observed_facts_digest": digest,
        "history_complete": True,
    }
    accepted = await _change(client, "POST", path, payload)
    assert accepted.status_code == 201, accepted.text

    async with financial_engine.begin() as connection:
        late = await book(
            connection, owner=owner, account=source.account, occurred_on="2020-10-01"
        )
    revoked = (await client.get(accepted.headers["location"])).json()
    assert revoked["revocation_reason"] == "facts_added"
    assert revoked["revoked_at"].endswith("Z")
    assert (await _change(client, "POST", path, payload)).json() == accepted.json()
    assert (
        await _change(client, "POST", path, payload | {"request_id": str(uuid4())})
    ).status_code == 409
    replacement = await _change(
        client,
        "POST",
        path,
        await _history_payload(client, path, bounds["start_date"], bounds["end_date"]),
    )
    assert replacement.status_code == 201, replacement.text
    async with financial_engine.begin() as connection:
        await cancel(connection, late)
    assert (await client.get(replacement.headers["location"])).json()[
        "revocation_reason"
    ] == "facts_removed"
    assert (await client.get(preview, params=bounds)).json()[
        "observed_facts_digest"
    ] == digest
    listing = (await client.get(path, params={"limit": 1})).json()
    continuation = (
        await client.get(path, params={"cursor": listing["next_cursor"]})
    ).json()
    assert continuation["next_cursor"] is None
    assert {
        item["revocation_reason"] for item in listing["items"] + continuation["items"]
    } == {"facts_added", "facts_removed"}


async def test_history_coverage_clips_merges_and_excludes_revoked(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    path = f"{account}/history-confirmations"
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    other_owner = UUID((await other.get(f"{AUTH}/me")).json()["id"])
    account_id = UUID(account.rsplit("/", 1)[-1])

    async def coverage(owner_id: UUID) -> list[accounts_service.HistoryRange]:
        async with AsyncSession(financial_engine) as session, transaction(session):
            return await accounts_service.history_coverage(
                session,
                user_id=owner_id,
                account_id=account_id,
                bounds=accounts_service.HistoryRange(
                    date(2020, 10, 2), date(2020, 10, 9)
                ),
            )

    assert await coverage(owner) == []
    created = []
    for start, end in (
        ("2020-10-01", "2020-10-03"),
        ("2020-10-03", "2020-10-04"),
        ("2020-10-05", "2020-10-06"),
        ("2020-10-08", "2020-10-10"),
    ):
        response = await _change(
            client, "POST", path, await _history_payload(client, path, start, end)
        )
        assert response.status_code == 201, response.text
        created.append(response.headers["location"])
    assert await coverage(other_owner) == []
    first = accounts_service.HistoryRange(date(2020, 10, 2), date(2020, 10, 6))
    last = accounts_service.HistoryRange(date(2020, 10, 8), date(2020, 10, 9))
    assert await coverage(owner) == [first, last]
    revoked = await _change(
        client, "POST", created[1] + "/revoke", {"request_id": str(uuid4())}
    )
    assert revoked.status_code == 200, revoked.text
    assert await coverage(owner) == [
        accounts_service.HistoryRange(date(2020, 10, 2), date(2020, 10, 3)),
        accounts_service.HistoryRange(date(2020, 10, 5), date(2020, 10, 6)),
        last,
    ]


async def test_history_review_and_confirmation_use_current_profile_day(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    path = f"{account}/history-confirmations"

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            assert tz == UTC
            return cls(2026, 11, 25, 21, tzinfo=UTC)

    monkeypatch.setattr(accounts_service, "datetime", FrozenDatetime)
    bounds = {"start_date": "2026-11-25", "end_date": "2026-11-25"}
    invalid = await client.get(f"{path}/preview", params=bounds)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["fields"] == [
        {"location": "query", "path": ["end_date"], "code": "invalid_value"}
    ]
    reversed_range = await client.get(
        f"{path}/preview", params=bounds | {"start_date": "2026-11-26"}
    )
    assert reversed_range.status_code == 422
    assert reversed_range.json()["error"]["fields"][0]["path"] == ["start_date"]
    assert (
        await _change(client, "PATCH", f"{AUTH}/me", {"timezone": "Europe/Saratov"})
    ).status_code == 200
    payload = await _history_payload(client, path, "2026-11-25", "2026-11-25")
    assert (
        await _change(client, "PATCH", f"{AUTH}/me", {"timezone": "UTC"})
    ).status_code == 200
    invalid = await _change(client, "POST", path, payload)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["fields"] == [
        {"location": "body", "path": ["end_date"], "code": "invalid_value"}
    ]
    assert (
        await _change(client, "PATCH", f"{AUTH}/me", {"timezone": "Europe/Saratov"})
    ).status_code == 200
    accepted = await _change(client, "POST", path, payload)
    assert accepted.status_code == 201, accepted.text
    assert (
        await _change(client, "PATCH", f"{AUTH}/me", {"timezone": "UTC"})
    ).status_code == 200
    assert (await _change(client, "POST", path, payload)).json() == accepted.json()


@pytest.mark.parametrize("revoke", [False, True])
async def test_history_state_and_audit_roll_back_on_commit_failure(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    financial_migrator: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
    revoke: bool,
) -> None:
    client, _ = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    path = f"{account}/history-confirmations"
    payload = await _history_payload(client, path, "2020-10-01", "2020-10-01")
    command = path
    if revoke:
        initial = await _change(client, "POST", path, payload)
        assert initial.status_code == 201, initial.text
        command = initial.headers["location"] + "/revoke"
        payload = {"request_id": str(uuid4())}
    before = (await client.get(path)).json()
    async with financial_migrator.begin() as connection:
        await connection.execute(
            text("""
                CREATE FUNCTION account_test_history_failure() RETURNS trigger
                LANGUAGE plpgsql
                AS $$ BEGIN RAISE EXCEPTION 'private-history-test-marker'; END $$
                """)
        )
        await connection.execute(
            text("""
                CREATE CONSTRAINT TRIGGER account_test_history_failure
                AFTER INSERT OR UPDATE ON history_confirmations
                DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION account_test_history_failure()
                """)
        )
    try:
        with caplog.at_level("DEBUG"):
            failed = await _change(client, "POST", command, payload)
        assert failed.status_code == 500
        assert failed.json()["error"]["code"] == "internal_error"
        assert "private-history-test-marker" not in failed.text + caplog.text
        assert (await client.get(path)).json() == before
        async with financial_engine.connect() as connection:
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM financial_actions WHERE request_id=:id"),
                    {"id": UUID(str(payload["request_id"]))},
                )
                == 0
            )
    finally:
        async with financial_migrator.begin() as connection:
            await connection.execute(
                text(
                    "DROP TRIGGER account_test_history_failure ON history_confirmations"
                )
            )
            await connection.execute(
                text("DROP FUNCTION account_test_history_failure()")
            )
    retry = await _change(client, "POST", command, payload)
    assert retry.status_code == (200 if revoke else 201), retry.text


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


def _balance_payload(balance: str) -> dict[str, str | bool]:
    return {"request_id": str(uuid4()), "balance": balance, "eod_balance": True}


async def test_read_account_balance_reports_provenance_and_exact_amounts(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = account_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    maximum = "9999999999999999.99"
    async with financial_engine.begin() as connection:
        source = await book(
            connection, (maximum, maximum), owner=owner, occurred_on="2020-10-02"
        )
    async with financial_engine.begin() as connection:
        await archive_account(connection, source)

    account = f"{ACCOUNTS}/{source.account}"
    path = f"{account}/balance/2020-10-02"
    response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    unknown = {
        "account_id": str(source.account),
        "balance_date": "2020-10-02",
        "currency_code": "RUB",
        "status": "unknown",
        "balance": None,
        "anchor": None,
        "reason": "no_anchor",
        "discrepancy": None,
    }
    assert response.json() == unknown

    created = await _change(
        client,
        "POST",
        f"{account}/balance-confirmations/2020-10-01",
        _balance_payload(maximum),
    )
    assert created.status_code == 201
    anchor = {
        "confirmation_id": created.json()["confirmation_id"],
        "balance_date": "2020-10-01",
    }
    response = await client.get(path)
    assert response.status_code == 200
    assert response.json() == unknown | {
        "anchor": anchor,
        "reason": "incomplete_history",
    }

    async with financial_engine.begin() as connection:
        await confirmation(connection, source, start="2020-10-02", end="2020-10-03")
    estimate = "29999999999999999.97"
    response = await client.get(path)
    assert response.status_code == 200
    assert response.json() == unknown | {
        "status": "estimated",
        "balance": estimate,
        "anchor": anchor,
        "reason": None,
    }

    created = await _change(
        client,
        "POST",
        f"{account}/balance-confirmations/2020-10-02",
        _balance_payload("0"),
    )
    assert created.status_code == 201
    confirmed_anchor = {
        "confirmation_id": created.json()["confirmation_id"],
        "balance_date": "2020-10-02",
    }
    before = await _account_history(financial_engine, owner)
    response = await client.get(path)
    assert response.status_code == 200
    assert response.json() == unknown | {
        "status": "confirmed",
        "balance": "0.00",
        "anchor": confirmed_anchor,
        "reason": None,
        "discrepancy": {
            "previous_anchor": anchor,
            "estimated_balance": estimate,
            "difference": "-29999999999999999.97",
        },
    }
    foreign = await other.get(path)
    missing = await other.get(f"{ACCOUNTS}/{uuid4()}/balance/2020-10-02")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
    assert foreign.json()["error"]["code"] == "not_found"
    assert (
        foreign.headers["cache-control"]
        == missing.headers["cache-control"]
        == "no-store"
    )

    later = await client.get(f"{account}/balance/2020-10-03")
    assert later.status_code == 200
    assert later.json() == unknown | {
        "balance_date": "2020-10-03",
        "status": "estimated",
        "balance": "0.00",
        "anchor": confirmed_anchor,
        "reason": None,
    }
    assert await _account_history(financial_engine, owner) == before


async def test_balance_reconciliation_follows_corrections_and_coverage_revocation(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = account_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        source = await book(
            connection, ("0.25",), owner=owner, occurred_on="2020-10-02"
        )
    account = f"{ACCOUNTS}/{source.account}"
    prior_path = f"{account}/balance-confirmations/2020-10-01"
    target_path = f"{account}/balance/2020-10-02"
    prior = await _change(client, "POST", prior_path, _balance_payload("1.00"))
    assert prior.status_code == 201
    target = await _change(
        client,
        "POST",
        f"{account}/balance-confirmations/2020-10-02",
        _balance_payload("1.25"),
    )
    assert target.status_code == 201
    uncovered = await client.get(target_path)
    assert uncovered.status_code == 200
    assert uncovered.json()["status"] == "confirmed"
    assert uncovered.json()["balance"] == "1.25"
    assert uncovered.json()["discrepancy"] is None

    async with financial_engine.begin() as connection:
        await confirmation(connection, source, start="2020-10-02", end="2020-10-02")
    assert (await client.get(target_path)).json() == uncovered.json()
    for corrected, estimated, difference in (
        ("0.90", "1.15", "0.10"),
        ("1.10", "1.35", "-0.10"),
    ):
        prior = await _change(
            client,
            "PATCH",
            prior_path,
            _balance_payload(corrected)
            | {"expected_confirmation_id": prior.json()["confirmation_id"]},
        )
        assert prior.status_code == 200
        response = await client.get(target_path)
        assert response.status_code == 200
        assert response.json() == uncovered.json() | {
            "discrepancy": {
                "previous_anchor": {
                    "confirmation_id": prior.json()["confirmation_id"],
                    "balance_date": "2020-10-01",
                },
                "estimated_balance": estimated,
                "difference": difference,
            }
        }

    async with financial_engine.begin() as connection:
        await cancel(connection, source)
    assert (await client.get(target_path)).json() == uncovered.json()


async def test_balance_follows_corrected_facts_after_history_is_reconfirmed(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = account_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        source = await book(
            connection, ("0.20",), owner=owner, occurred_on="2020-10-02"
        )
        await book(
            connection,
            ("-0.10",),
            owner=owner,
            account=source.account,
            occurred_on="2020-10-04",
        )

    account = f"{ACCOUNTS}/{source.account}"
    history = f"{account}/history-confirmations"
    target_path = f"{account}/balance/2020-10-04"
    anchor = await _change(
        client,
        "POST",
        f"{account}/balance-confirmations/2020-10-01",
        _balance_payload("1.00"),
    )
    assert anchor.status_code == 201
    complete = await _change(
        client,
        "POST",
        history,
        await _history_payload(client, history, "2020-10-02", "2020-10-04"),
    )
    assert complete.status_code == 201

    estimated = {
        "account_id": str(source.account),
        "balance_date": "2020-10-04",
        "currency_code": "RUB",
        "status": "estimated",
        "balance": "1.10",
        "anchor": {
            "confirmation_id": anchor.json()["confirmation_id"],
            "balance_date": "2020-10-01",
        },
        "reason": None,
        "discrepancy": None,
    }
    response = await client.get(target_path)
    assert response.status_code == 200
    assert response.json() == estimated

    async with financial_engine.begin() as connection:
        await cancel(connection, source)
    revoked = await client.get(complete.headers["location"])
    assert revoked.status_code == 200
    assert revoked.json()["revocation_reason"] == "facts_removed"
    unavailable = estimated | {
        "status": "unknown",
        "balance": None,
        "reason": "incomplete_history",
    }
    response = await client.get(target_path)
    assert response.status_code == 200
    assert response.json() == unavailable

    async with financial_engine.begin() as connection:
        await book(
            connection,
            ("0.30",),
            owner=owner,
            account=source.account,
            occurred_on="2020-10-02",
        )
    response = await client.get(target_path)
    assert response.status_code == 200
    assert response.json() == unavailable

    renewed = await _change(
        client,
        "POST",
        history,
        await _history_payload(client, history, "2020-10-02", "2020-10-04"),
    )
    assert renewed.status_code == 201
    response = await client.get(target_path)
    assert response.status_code == 200
    assert response.json() == estimated | {"balance": "1.20"}


async def test_balance_confirmation_preserves_history_and_replays_original_result(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = account_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        source = await book(connection, owner=owner)
        await confirmation(connection, source)

    account = f"{ACCOUNTS}/{source.account}"
    path = f"{account}/balance-confirmations/2020-11-25"
    missing = f"{ACCOUNTS}/{uuid4()}/balance-confirmations/2020-11-25"
    before = await _account_history(financial_engine, owner)
    absent = await client.get(path)
    assert absent.status_code == 404
    payload = _balance_payload("-9999999999999999.990")
    response = await _change(client, "POST", path, payload)
    assert response.status_code == 201, response.text
    assert response.headers["location"] == path
    assert response.headers["cache-control"] == "no-store"
    original = response.json()
    assert original == {
        "confirmation_id": original["confirmation_id"],
        "account_id": str(source.account),
        "balance_date": "2020-11-25",
        "balance": "-9999999999999999.99",
        "confirmed_at": original["confirmed_at"],
    }
    assert original["confirmed_at"].endswith("Z")
    assert (await client.get(path)).json() == original

    assert (
        await _change(client, "POST", path, _balance_payload("0"))
    ).status_code == 409
    edit = _balance_payload("-0.000") | {
        "expected_confirmation_id": original["confirmation_id"]
    }
    wrong_date = f"{account}/balance-confirmations/2020-11-24"
    absent_patch = await _change(client, "PATCH", wrong_date, edit)
    assert absent_patch.status_code == 404
    assert absent_patch.json() == absent.json()
    for method, data in (("POST", payload), ("PATCH", edit)):
        foreign = await _change(other, method, path, data)
        nonexistent = await _change(other, method, missing, data)
        assert foreign.status_code == nonexistent.status_code == 404
        assert foreign.json() == nonexistent.json() == absent.json()
    assert (
        (await other.get(path)).json()
        == (await other.get(missing)).json()
        == absent.json()
    )

    archive = {"request_id": str(uuid4())}
    assert (
        await _change(client, "POST", f"{account}/archive", archive)
    ).status_code == 200
    archive_collision = await _change(
        client, "POST", wrong_date, payload | {"request_id": archive["request_id"]}
    )
    assert archive_collision.status_code == 409
    archived_create = await _change(
        client, "POST", wrong_date, _balance_payload("1.230")
    )
    assert archived_create.status_code == 201
    assert archived_create.json()["balance"] == "1.23"

    corrected = await _change(client, "PATCH", path, edit)
    assert corrected.status_code == 200, corrected.text
    zero = corrected.json()
    assert zero["balance"] == "0.00"
    assert zero["confirmation_id"] != original["confirmation_id"]
    stale = await _change(client, "PATCH", path, edit | {"request_id": str(uuid4())})
    assert stale.status_code == 409
    latest = await _change(
        client,
        "PATCH",
        path,
        _balance_payload("9999999999999999.99")
        | {"expected_confirmation_id": zero["confirmation_id"]},
    )
    assert latest.status_code == 200
    assert latest.json()["balance"] == "9999999999999999.99"
    assert (await client.get(path)).json() == latest.json()

    replay = await _change(
        client, "POST", path, payload | {"balance": original["balance"]}
    )
    assert replay.status_code == 201
    assert replay.headers["location"] == path
    assert replay.json() == original
    replay = await _change(client, "PATCH", path, edit | {"balance": "0"})
    assert replay.status_code == 200
    assert replay.json() == zero
    changed_payloads = (
        ("POST", path, payload | {"balance": "123"}),
        ("POST", wrong_date, payload),
        ("PATCH", path, edit | {"expected_confirmation_id": zero["confirmation_id"]}),
        ("POST", path, payload | {"request_id": edit["request_id"], "balance": "0"}),
        ("POST", f"{account}/restore", {"request_id": payload["request_id"]}),
    )
    for method, target, data in changed_payloads:
        assert (await _change(client, method, target, data)).status_code == 409
    assert (await client.get(path)).json() == latest.json()

    after = await _account_history(financial_engine, owner)
    before.pop("balance_confirmations")
    after.pop("balance_confirmations")
    assert after == before
    async with financial_engine.connect() as connection:
        stored = (
            (
                await connection.execute(
                    text("""
                    SELECT b.id, b.balance, a.created_at, a.details,
                           r.reason_code, r.reason, r.details AS revocation
                    FROM balance_confirmations b
                    JOIN financial_actions a ON a.user_id=b.user_id AND a.id=b.confirmation_action_id
                    LEFT JOIN financial_actions r ON r.user_id=b.user_id AND r.id=b.revocation_action_id
                    WHERE b.user_id=:owner AND b.account_id=:account AND b.balance_date=DATE '2020-11-25'
                    """),
                    {"owner": owner, "account": source.account},
                )
            )
            .mappings()
            .all()
        )
    assert len(stored) == 3
    by_id = {str(row["id"]): row for row in stored}
    for result in (original, zero, latest.json()):
        row = by_id[result["confirmation_id"]]
        assert str(row["balance"]) == result["balance"]
        assert row["created_at"] == datetime.fromisoformat(result["confirmed_at"])
        plan = row["details"]["accepted_plan"]
        assert plan["consents"] == ["eod_balance"]
        assert plan["parameters"]["balance"] == result["balance"]
    for revoked, replacement in ((original, zero), (zero, latest.json())):
        row = by_id[revoked["confirmation_id"]]
        assert row["reason_code"] == "balance_corrected"
        assert row["reason"]
        assert row["revocation"]["accepted_plan"]["parameters"] == {
            "confirmation_id": revoked["confirmation_id"],
            "replacement_confirmation_id": replacement["confirmation_id"],
        }
    assert by_id[latest.json()["confirmation_id"]]["revocation"] is None


async def test_confirmed_balance_uses_completed_day_in_current_profile_zone(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    path = f"{account}/balance-confirmations/2026-11-25"

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            assert tz == UTC
            return cls(2026, 11, 25, 21, tzinfo=UTC)

    monkeypatch.setattr(accounts_service, "datetime", FrozenDatetime)
    payload = _balance_payload("10")
    invalid = {"location": "path", "path": ["balance_date"], "code": "invalid_value"}
    response = await _change(client, "POST", path, payload)
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [invalid]
    response = await client.get(f"{account}/balance/2026-11-25")
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [invalid]
    zone = await _change(client, "PATCH", f"{AUTH}/me", {"timezone": "Europe/Saratov"})
    assert zone.status_code == 200
    response = await _change(client, "POST", path, payload)
    assert response.status_code == 201
    original = response.json()
    assert (await client.get(f"{account}/balance/2026-11-25")).json()["balance"] == (
        "10.00"
    )
    for day in ("2026-11-26", "2026-11-27"):
        response = await _change(
            client,
            "POST",
            f"{account}/balance-confirmations/{day}",
            _balance_payload("10"),
        )
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == [invalid]
        response = await client.get(f"{account}/balance/{day}")
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == [invalid]
    zone = await _change(client, "PATCH", f"{AUTH}/me", {"timezone": "UTC"})
    assert zone.status_code == 200
    response = await _change(
        client,
        "PATCH",
        path,
        _balance_payload("20")
        | {"expected_confirmation_id": original["confirmation_id"]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [invalid]
    assert (await client.get(path)).json() == original
    replay = await _change(client, "POST", path, payload)
    assert replay.status_code == 201 and replay.json() == original


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("same_request", [True, False])
async def test_parallel_balance_writes_are_serialized(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    method: str,
    same_request: bool,
) -> None:
    client, _ = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    path = f"{account}/balance-confirmations/2020-11-25"
    payload = _balance_payload("10")
    success = 201 if method == "POST" else 200
    if method == "PATCH":
        original = await _change(client, "POST", path, _balance_payload("15"))
        assert original.status_code == 201
        payload["expected_confirmation_id"] = original.json()["confirmation_id"]
    first, second = await asyncio.gather(
        _change(client, method, path, payload),
        _change(
            client,
            method,
            path,
            payload if same_request else payload | {"request_id": str(uuid4())},
        ),
    )
    if same_request:
        assert first.status_code == second.status_code == success
        assert first.json() == second.json()
    else:
        assert sorted((first.status_code, second.status_code)) == [success, 409]
    async with financial_engine.connect() as connection:
        assert (
            await connection.execute(
                text("""
            SELECT count(*), count(*) FILTER (WHERE revocation_action_id IS NULL)
            FROM balance_confirmations
            """)
            )
        ).one() == (1 if method == "POST" else 2, 1)


async def test_balance_correction_rolls_back_both_actions_on_commit_failure(
    account_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    financial_migrator: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = account_clients
    account = (await _create(client, "Synthetic")).headers["location"]
    path = f"{account}/balance-confirmations/2020-11-25"
    initial = await _change(client, "POST", path, _balance_payload("15"))
    assert initial.status_code == 201
    original = initial.json()
    payload = _balance_payload("9876543210.12") | {
        "expected_confirmation_id": original["confirmation_id"]
    }
    async with financial_migrator.begin() as connection:
        await connection.execute(
            text("""
            CREATE FUNCTION account_test_balance_failure() RETURNS trigger
            LANGUAGE plpgsql
            AS $$ BEGIN RAISE EXCEPTION 'private-balance-correction-marker'; END $$
            """)
        )
        await connection.execute(
            text("""
            CREATE CONSTRAINT TRIGGER account_test_balance_failure
            AFTER INSERT ON balance_confirmations DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION account_test_balance_failure()
            """)
        )
    try:
        with caplog.at_level("DEBUG"):
            failed = await _change(client, "PATCH", path, payload)
        assert failed.status_code == 500
        assert failed.json()["error"]["code"] == "internal_error"
        assert failed.headers["cache-control"] == "no-store"
        assert "database_error" in caplog.text
        for marker in ("private-balance-correction-marker", "9876543210.12"):
            assert marker not in failed.text + caplog.text
        assert (await client.get(path)).json() == original
        async with financial_engine.connect() as connection:
            assert (
                await connection.scalars(
                    text("SELECT action_type FROM financial_actions")
                )
            ).all() == ["confirm_balance"]
            assert (
                await connection.scalar(
                    text("SELECT count(*) FROM balance_confirmations")
                )
                == 1
            )
    finally:
        async with financial_migrator.begin() as connection:
            await connection.execute(
                text(
                    "DROP TRIGGER account_test_balance_failure ON balance_confirmations"
                )
            )
            await connection.execute(
                text("DROP FUNCTION account_test_balance_failure()")
            )
    retry = await _change(client, "PATCH", path, payload)
    assert retry.status_code == 200
    assert retry.json()["balance"] == "9876543210.12"
