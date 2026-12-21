"""Import preview through HTTP and the production PostgreSQL constraints."""

import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from financeiq.main import create_app
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from financeiq.modules.imports import preview, staging
from financeiq.modules.imports.models import ImportAttempt
from financeiq.modules.imports.preview_repository import persist_mapping_choices
from financeiq.modules.imports.upload import ReceivedWorkbook
from financeiq.modules.imports.xlsx_parser import parse_workbook
from financeiq.modules.imports.xlsx_types import WorkbookEvent
from tests.support.financial import book, cancel
from tests.support.money_manager_xlsx import build_workbook
from tests.support.postgres import TestPostgres

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]
IMPORTS = "/api/v1/imports"
ORIGIN = "https://test"


@pytest_asyncio.fixture
async def clients(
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
    if sys.platform != "linux":

        @asynccontextmanager
        async def local_parser(
            workbook: ReceivedWorkbook, *, deadline: float
        ) -> AsyncIterator[AsyncIterator[WorkbookEvent]]:
            async def events() -> AsyncIterator[WorkbookEvent]:
                for event in parse_workbook(
                    workbook.path, today=datetime.now(UTC).date()
                ):
                    yield event

            yield events()

        monkeypatch.setattr(staging, "parse_received_workbook", local_parser)

    app = create_app()
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 12345))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport, base_url=ORIGIN, headers={"Origin": ORIGIN}
        ) as first,
        httpx.AsyncClient(
            transport=transport, base_url=ORIGIN, headers={"Origin": ORIGIN}
        ) as other,
    ):
        for label, client in (("first", first), ("other", other)):
            credentials = {
                "email": f"{label}@example.org",
                "password": "Synthetic import credentials",
            }
            response = await client.post(
                "/api/v1/auth/register", json=credentials | {"timezone": "UTC"}
            )
            assert response.status_code == 201, response.text
            assert (
                await client.post("/api/v1/auth/login", json=credentials)
            ).status_code == 204
        yield first, other


def headers(client: httpx.AsyncClient) -> dict[str, str]:
    return {CSRF_HEADER: client.cookies[CSRF_COOKIE]}


async def upload(client: httpx.AsyncClient, case: str) -> httpx.Response:
    return await client.post(
        IMPORTS,
        headers=headers(client),
        files={"file": ("sample.xlsx", build_workbook(case))},
    )


async def account(client: httpx.AsyncClient, name: str) -> str:
    response = await client.post(
        "/api/v1/accounts", json={"name": name}, headers=headers(client)
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def test_import_publishes_and_remaps_without_financial_changes(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = clients
    assert (await client.post(IMPORTS, content=b"malformed")).status_code == 403
    response = await upload(client, "approved")
    assert response.status_code == 201, response.text
    path = response.headers["location"]
    original = response.json()
    assert original["status"] == "preview"
    assert original["summary"]["totals"] == {
        "currency": "RUB",
        "inflow": "6300.00",
        "outflow": "-2210.25",
        "net": "4089.75",
    }
    assert original["summary"]["required_actions"] == ["map_accounts", "confirm_source"]
    assert (await client.get(path)).json() == original
    foreign_response = await other.get(path)
    assert foreign_response.status_code == 404
    assert (
        foreign_response.json()
        == (await other.get(f"{IMPORTS}/attempts/{uuid4()}/preview")).json()
    )

    old_page = (await client.get(f"{path}/rows", params={"limit": 1})).json()
    mapping_items = (await client.get(f"{path}/mappings")).json()["items"]
    first = await account(client, "Wallet")
    second = await account(client, "Savings")
    foreign = await account(other, "Private account")
    choices = [
        {"mapping_id": item["mapping_id"], "account_id": target}
        for item, target in zip(mapping_items, (first, second), strict=True)
    ]
    request = {
        "expected_preview_version": original["preview_version"],
        "mappings": choices,
    }
    invalid = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json=request | {"mappings": [choices[0] | {"account_id": foreign}, choices[1]]},
    )
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["error"]["issues"][0]["code"] == "account_unavailable"
    assert foreign not in invalid.text
    mapped = await client.put(f"{path}/mappings", json=request, headers=headers(client))
    assert mapped.status_code == 200, mapped.text
    version = mapped.json()["preview_version"]
    assert version == original["preview_version"] + 1
    assert mapped.json()["preview_digest"] != original["preview_digest"]
    assert mapped.json()["expires_at"] == original["expires_at"]
    assert mapped.json()["summary"]["proposed_insert_count"] == 7
    rows = (await client.get(f"{path}/rows")).json()["items"]
    assert sum(len(row["movements"]) for row in rows) == 7
    assert (
        await client.get(f"{path}/rows", params={"cursor": old_page["next_cursor"]})
    ).status_code == 422
    assert (
        await client.put(f"{path}/mappings", json=request, headers=headers(client))
    ).status_code == 409
    same = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json=request | {"expected_preview_version": version},
    )
    assert same.json() == mapped.json()
    remapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": version,
            "mappings": [item | {"account_id": second} for item in choices],
        },
    )
    assert remapped.status_code == 200, remapped.text
    assert remapped.json()["preview_version"] == version + 1
    rows = (await client.get(f"{path}/rows")).json()["items"]
    assert {move["account_id"] for row in rows for move in row["movements"]} == {second}
    assert (await upload(client, "approved")).json() == remapped.json()
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 0
        assert (
            await connection.scalar(text("SELECT count(*) FROM financial_actions")) == 0
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM import_movements WHERE fingerprint IS NOT NULL"
                )
            )
            == 7
        )


@pytest.mark.parametrize(
    ("case", "status", "code", "has_totals"),
    [
        ("empty_workbook", "preview", "empty_workbook", True),
        ("late_invalid_headers", "rejected", "invalid_headers", False),
        ("invalid_transfer_side", "preview", None, False),
    ],
)
async def test_import_exposes_diagnostics_without_partial_totals(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    case: str,
    status: str,
    code: str | None,
    has_totals: bool,
) -> None:
    client, _ = clients
    response = await upload(client, case)
    assert response.status_code == 201, response.text
    preview = response.json()
    assert preview["status"] == status
    assert (preview["issue"] or {}).get("code") == code
    assert ((preview["summary"] or {}).get("totals") is not None) == has_totals
    assert (await client.get(response.headers["location"])).json() == preview
    if code is None:
        rows = (await client.get(response.headers["location"] + "/rows")).json()[
            "items"
        ]
        broken = next(row for row in rows if row["errors"])
        assert broken["errors"][0]["side"] in ("incoming", "outgoing")
        assert not broken["movements"]


async def test_preview_match_and_observation_pages(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = clients
    target = await account(client, "Main")
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": UUID(target)}
        )
        existing = await book(
            connection,
            ("-1000.00",),
            owner=owner,
            account=UUID(target),
            occurred_on="2026-10-01",
        )
        category = await connection.scalar(
            text(
                "SELECT id FROM categories WHERE user_id=:id AND kind='expense' LIMIT 1"
            ),
            {"id": owner},
        )
    rule = await client.post(
        "/api/v1/categorization-rules",
        headers=headers(client),
        json={"category_id": str(category), "pattern": "Продукты", "priority": 1},
    )
    assert rule.status_code == 201, rule.text
    response = await upload(client, "approved")
    assert response.status_code == 201, response.text
    path = response.headers["location"]
    mappings = (await client.get(f"{path}/mappings")).json()["items"]
    mapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": response.json()["preview_version"],
            "mappings": [
                {"mapping_id": item["mapping_id"], "account_id": target}
                for item in mappings
            ],
        },
    )
    assert mapped.status_code == 200, mapped.text
    rows = (await client.get(path + "/rows")).json()["items"]
    groceries = next(
        move for row in rows for move in row["movements"] if move["amount"] == "-200.25"
    )
    assert groceries["proposal"]["category"] == {
        "category_id": str(category),
        "rule_id": rule.json()["id"],
        "origin": "rule",
    }
    move = next(
        move
        for row in rows
        for move in row["movements"]
        if move["side"] == "single" and move["amount"] == "-1000.00"
    )
    assert move["proposal"]["decision"] == "pending", move
    group = move["proposal"]["match_group_id"]
    found = await client.get(
        f"{path}/matches/{group}", params={"movement_id": move["movement_id"]}
    )
    assert found.status_code == 200, found.text
    fact = found.json()["items"][0]
    assert fact["fact_id"] == str(existing.facts[0])
    observations = await client.get(
        f"{path}/matches/{group}/{fact['fact_id']}/observations"
    )
    assert observations.status_code == 200, observations.text
    assert observations.json()["items"][0]["observation_id"] == str(
        existing.movements[0]
    )


async def test_expired_and_cancelled_reuploads_return_saved_state(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = clients
    target = UUID(await account(client, "Main"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        seeded = []
        for case, accepted in (("approved", True), ("empty_workbook", False)):
            data = build_workbook(case)
            batch_id = uuid4()
            await connection.execute(
                text(
                    "INSERT INTO import_batches(id,user_id,source_code,format_code,file_sha256,byte_size) "
                    "VALUES (:id,:owner,'money_manager','money_manager_xlsx_v1',:sha,:size)"
                ),
                {
                    "id": batch_id,
                    "owner": owner,
                    "sha": sha256(data).digest(),
                    "size": len(data),
                },
            )
            seeded.append(
                await book(
                    connection,
                    owner=owner,
                    account=target,
                    batch=batch_id,
                    accept=accepted,
                )
            )
        cancellation = await cancel(connection, seeded[0])
    repeated = await upload(client, "approved")
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["batch_id"] == str(seeded[0].batch)
    assert repeated.json()["status"] == "accepted"
    assert repeated.json()["cancellation_id"] == str(cancellation)
    assert repeated.json()["accepted_result"] is not None
    expired = await upload(client, "empty_workbook")
    assert expired.status_code == 200, expired.text
    assert expired.json()["batch_id"] == str(seeded[1].batch)
    assert expired.json()["status"] == "expired"
    assert expired.json()["issue"]["code"] == "preview_expired"
    assert expired.json()["summary"] is None
    assert (await client.get(expired.headers["location"] + "/rows")).status_code == 409
    assert (await upload(other, "approved")).status_code == 201


async def test_mapping_publication_rolls_back_after_write_failure(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = clients
    target = await account(client, "Main")
    response = await upload(client, "approved")
    assert response.status_code == 201, response.text
    path = response.headers["location"]
    before = response.json()
    mappings = (await client.get(f"{path}/mappings")).json()["items"]
    payload = {
        "expected_preview_version": before["preview_version"],
        "mappings": [
            {"mapping_id": item["mapping_id"], "account_id": target}
            for item in mappings
        ],
    }
    persist = persist_mapping_choices

    async def fail_after_mapping_write(
        session: AsyncSession,
        attempt: ImportAttempt,
        *,
        changed: dict[UUID, UUID],
        prepared: Sequence[tuple[UUID, UUID, bytes]],
    ) -> None:
        await persist(session, attempt, changed=changed, prepared=prepared)
        written = await session.scalar(
            text("SELECT count(*) FROM import_movements WHERE fingerprint IS NOT NULL")
        )
        assert written == 7
        # A failing SQL statement forces a transaction rollback during publication.
        await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(preview, "persist_mapping_choices", fail_after_mapping_write)
    failed = await client.put(f"{path}/mappings", headers=headers(client), json=payload)
    assert failed.status_code == 500, failed.text
    assert (await client.get(path)).json() == before
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM import_movements WHERE fingerprint IS NOT NULL"
                )
            )
            == 0
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM import_account_mappings WHERE account_id IS NOT NULL"
                )
            )
            == 0
        )
    monkeypatch.setattr(preview, "persist_mapping_choices", persist)
    assert (
        await client.put(f"{path}/mappings", headers=headers(client), json=payload)
    ).status_code == 200
