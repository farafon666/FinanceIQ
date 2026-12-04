"""Exercise the protected category API under the PostgreSQL runtime role."""

import asyncio
import json
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import create_session_factory, transaction
from financeiq.main import create_app
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from financeiq.modules.auth.passwords import hash_password
from financeiq.modules.auth.repository import insert_user
from financeiq.modules.categories.models import Category
from tests.support.postgres import TestPostgres

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

AUTH = "/api/v1/auth"
CATEGORIES = "/api/v1/categories"
ORIGIN = "https://test"
PASSWORD = "Synthetic category test password"


@pytest_asyncio.fixture
async def category_clients(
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
    first_email, empty_email = "first@example.org", "empty@example.org"
    password_hash = await hash_password(PASSWORD)
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        assert await insert_user(
            session, email=empty_email, password_hash=password_hash, timezone="UTC"
        )
    app = create_app()
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 12345))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as first,
        httpx.AsyncClient(transport=transport, base_url=ORIGIN) as empty,
    ):
        response = await first.post(
            f"{AUTH}/register",
            json={"email": first_email, "password": PASSWORD, "timezone": "UTC"},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 201
        for client, email in ((first, first_email), (empty, empty_email)):
            response = await client.post(
                f"{AUTH}/login",
                json={"email": email, "password": PASSWORD},
                headers={"Origin": ORIGIN},
            )
            assert response.status_code == 204
        yield first, empty


def _write_headers(client: httpx.AsyncClient) -> dict[str, str]:
    return {"Origin": ORIGIN, CSRF_HEADER: client.cookies[CSRF_COOKIE]}


async def _create(
    client: httpx.AsyncClient, name: str, *, kind: str = "expense"
) -> httpx.Response:
    return await client.post(
        CATEGORIES, json={"kind": kind, "name": name}, headers=_write_headers(client)
    )


async def test_list_detail_and_rename_include_archived_and_preserve_scope(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    first, other = category_clients
    initial = await first.get(CATEGORIES)
    assert initial.status_code == 200
    assert initial.headers["cache-control"] == "no-store"
    items = initial.json()["items"]
    assert len(items) == 10
    assert sum(item["kind"] == "income" for item in items) == 3
    assert [item["id"] for item in items] == sorted(item["id"] for item in items)
    empty = await other.get(CATEGORIES)
    assert empty.status_code == 200 and empty.json() == {"items": []}

    created = await _create(first, "  Cafe\u0301\t\u00a0у дома  ")
    assert created.status_code == 201
    assert created.headers["cache-control"] == "no-store"
    category = created.json()
    assert set(category) == {"id", "kind", "name", "created_at", "archived_at"}
    assert category["kind"] == "expense" and category["name"] == "Café у дома"
    assert category["created_at"].endswith("Z")
    assert category["archived_at"] is None
    detail = created.headers["location"]
    assert detail == f"{CATEGORIES}/{category['id']}"
    assert (await first.get(detail)).json() == category

    owner = UUID((await first.get(f"{AUTH}/me")).json()["id"])
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        await lock_financial_owner(session, owner)
        await session.execute(
            update(Category)
            .where(Category.user_id == owner, Category.id == UUID(category["id"]))
            .values(archived_at=func.clock_timestamp())
        )
    replacement = await _create(first, category["name"])
    assert replacement.status_code == 201
    archived = (await first.get(detail)).json()
    assert archived["archived_at"].endswith("Z")
    assert archived in (await first.get(CATEGORIES)).json()["items"]
    renamed = await first.patch(
        detail, json={"name": " Продукты "}, headers=_write_headers(first)
    )
    assert renamed.status_code == 200
    assert renamed.json() == archived | {"name": "Продукты"}

    for method in ("GET", "PATCH"):
        write = {"name": "Чужая"} if method == "PATCH" else None
        foreign = await other.request(
            method, detail, json=write, headers=_write_headers(other)
        )
        missing = await other.request(
            method, f"{CATEGORIES}/{uuid4()}", json=write, headers=_write_headers(other)
        )
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json()
        assert foreign.headers["cache-control"] == "no-store"
    assert (await first.get(detail)).json() == renamed.json()


async def test_normalized_name_conflicts_are_scoped_and_atomic(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    first, other = category_clients
    first_response, second_response = await asyncio.gather(
        _create(first, "Straße"), _create(first, " STRASSE ")
    )
    assert sorted(
        response.status_code for response in (first_response, second_response)
    ) == [201, 409]
    created, conflict = sorted(
        (first_response, second_response), key=lambda r: r.status_code
    )
    assert conflict.json()["error"]["code"] == "conflict"
    assert conflict.headers["cache-control"] == "no-store"
    category = created.json()
    assert [
        item
        for item in (await first.get(CATEGORIES)).json()["items"]
        if item["kind"] == "expense" and item["name"].casefold() == "strasse"
    ] == [category]

    assert (await _create(first, "strasse", kind="income")).status_code == 201
    assert (await _create(other, "strasse")).status_code == 201
    detail = created.headers["location"]
    response = await first.patch(
        detail, json={"name": " ПРОДУКТЫ "}, headers=_write_headers(first)
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert (await first.get(detail)).json() == category

    for _ in range(2):
        response = await first.patch(
            detail, json={"name": "Strasse"}, headers=_write_headers(first)
        )
        assert response.status_code == 200
        assert response.json() == category | {"name": "Strasse"}


async def test_category_access_and_validation_use_public_errors(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    first, _ = category_clients
    headers = _write_headers(first)
    for rejected_headers, status in (
        ({CSRF_HEADER: headers[CSRF_HEADER]}, 403),
        (headers | {"Origin": "https://other.invalid"}, 403),
        ({"Origin": ORIGIN}, 403),
        (headers, 400),
    ):
        response = await first.post(
            CATEGORIES,
            content=b"{",
            headers=rejected_headers | {"Content-Type": "application/json"},
        )
        assert response.status_code == status
        assert response.headers["cache-control"] == "no-store"

    for payload, path in (
        ({"kind": "transfer", "name": "Приход"}, ["kind"]),
        ({"kind": "expense", "name": 123}, ["name"]),
        ({"kind": "expense", "name": " \t"}, ["name"]),
        ({"kind": "income", "name": " Без\u00a0КАТЕГОРИИ "}, ["name"]),
        ({"kind": "expense", "name": "x" * 101}, ["name"]),
        ({"kind": "expense", "name": "a\x00b"}, ["name"]),
        ({"kind": "expense", "name": "a\ud800b"}, ["name"]),
        ({"kind": "expense", "name": "Имя", "hidden-key": "hidden-value"}, []),
    ):
        response = await first.post(
            CATEGORIES,
            content=json.dumps(payload),
            headers=headers | {"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert response.json()["error"]["fields"][0]["path"] == path
        assert "hidden-" not in response.text

    created = await _create(first, "Валидное имя")
    assert created.status_code == 201
    response = await first.patch(
        created.headers["location"],
        json={"name": "Имя", "kind": "income"},
        headers=headers,
    )
    assert response.status_code == 422
    assert (await first.get(created.headers["location"])).json() == created.json()
    first.cookies.clear()
    for method in ("GET", "POST"):
        response = await first.request(method, CATEGORIES, headers=headers)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"
