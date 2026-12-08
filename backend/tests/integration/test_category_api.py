"""Exercise the protected category API under the PostgreSQL runtime role."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_object_session

from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import create_session_factory, transaction
from financeiq.main import create_app
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from financeiq.modules.auth.passwords import hash_password
from financeiq.modules.auth.repository import insert_user
from financeiq.modules.categories.domain import RuleMatch, find_first_match
from financeiq.modules.categories.models import CategorizationRule, Category
from financeiq.modules.categories.repository import (
    CategorizationRuleRepository,
    CategoryRepository,
)
from financeiq.modules.categories.rule_service import load_matching_rules
from financeiq.shared.financial_evidence import TransactionKind
from tests.support.financial import book, cancel, classify, confirmation, snapshot
from tests.support.postgres import TestPostgres

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

AUTH = "/api/v1/auth"
CATEGORIES = "/api/v1/categories"
RULES = "/api/v1/categorization-rules"
PRIORITIES = f"{RULES}/priorities"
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


async def _create_rule(
    client: httpx.AsyncClient, category_id: str, priority: int, *, active: bool = True
) -> dict[str, Any]:
    response = await client.post(
        RULES,
        json={
            "category_id": category_id,
            "pattern": "Synthetic pattern",
            "priority": priority,
            "is_active": active,
        },
        headers=_write_headers(client),
    )
    assert response.status_code == 201
    return dict(response.json())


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


@pytest.mark.parametrize("action", ["archive", "restore"])
async def test_category_lifecycle_requires_owner_and_protected_write(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient], action: str
) -> None:
    first, other = category_clients
    created = await _create(first, "Lifecycle scope")
    detail = created.headers["location"]
    path = f"{detail}/{action}"
    headers = _write_headers(first)
    for rejected_headers in (
        {CSRF_HEADER: headers[CSRF_HEADER]},
        headers | {"Origin": "https://other.invalid"},
        {"Origin": ORIGIN},
        headers | {CSRF_HEADER: "invalid"},
    ):
        response = await first.post(path, headers=rejected_headers)
        assert response.status_code == 403
        assert response.headers["cache-control"] == "no-store"

    foreign = await other.post(path, headers=_write_headers(other))
    missing = await other.post(
        f"{CATEGORIES}/{uuid4()}/{action}", headers=_write_headers(other)
    )
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
    assert foreign.headers["cache-control"] == "no-store"
    invalid = await first.post(f"{CATEGORIES}/invalid/{action}", headers=headers)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["fields"][0]["path"] == ["category_id"]
    assert invalid.headers["cache-control"] == "no-store"
    assert (await first.get(detail)).json() == created.json()
    first.cookies.clear()
    anonymous = await first.post(path, headers=headers)
    assert anonymous.status_code == 401
    assert anonymous.headers["cache-control"] == "no-store"


async def test_category_archive_and_restore_preserve_history_and_disable_rules(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = category_clients
    created = await _create(client, "Lifecycle history")
    category = created.json()
    category_id = category["id"]
    detail = created.headers["location"]
    headers = _write_headers(client)
    first = await _create_rule(client, category_id, 10)
    second = await _create_rule(client, category_id, 20)
    disabled = await _create_rule(client, category_id, 20, active=False)
    other_category = (await _create(client, "Unrelated")).json()["id"]
    unrelated = await _create_rule(client, other_category, 30)

    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    async with financial_engine.begin() as connection:
        active = await book(connection, owner=owner, occurred_on="2020-10-02")
        cancelled = await book(connection, owner=owner, occurred_on="2020-10-02")
        for value, rule in ((active, first), (cancelled, second)):
            await classify(
                connection,
                value,
                value.facts[0],
                kind="set_category",
                changes={
                    "category_id": UUID(category_id),
                    "category_origin": "rule",
                    "categorization_rule_id": UUID(rule["id"]),
                },
            )
        await cancel(connection, cancelled)
        anchor = await confirmation(
            connection, active, balance=True, start="2020-10-01"
        )
        history = await confirmation(
            connection, active, start="2020-10-02", end="2020-10-02"
        )
        before = {
            value.facts[0]: await snapshot(connection, value.facts[0])
            for value in (active, cancelled)
        }

    account = f"/api/v1/accounts/{active.account}"
    balance_path = f"{account}/balance/2020-10-02"
    history_path = f"{account}/history-confirmations/{history}"
    balance_before = await client.get(balance_path)
    history_before = await client.get(history_path)
    assert balance_before.status_code == history_before.status_code == 200
    balance = balance_before.json()
    assert balance["status"] == "estimated"
    assert balance["balance"] == "-100.00"
    assert balance["anchor"]["confirmation_id"] == str(anchor)
    assert history_before.json()["revoked_at"] is None

    archived = await client.post(f"{detail}/archive", headers=headers)
    assert archived.status_code == 200
    assert archived.headers["cache-control"] == "no-store"
    archived_at = archived.json()["archived_at"]
    assert archived_at.endswith("Z")
    assert datetime.fromisoformat(archived_at) >= datetime.fromisoformat(
        category["created_at"]
    )
    assert archived.json() == category | {"archived_at": archived_at}
    assert archived.json() in (await client.get(CATEGORIES)).json()["items"]
    assert (await client.get(detail)).json() == archived.json()

    first_path = f"{RULES}/{first['id']}"
    blocked = await client.patch(first_path, json={"is_active": True}, headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "rule_category_archived"

    for action, expected in (
        ("archive", archived.json()),
        ("restore", category),
        ("restore", category),
    ):
        response = await client.post(f"{detail}/{action}", headers=headers)
        assert response.status_code == 200
        assert response.json() == expected
        assert response.headers["cache-control"] == "no-store"
        for rule in (first, second, disabled, unrelated):
            stored = await client.get(f"{RULES}/{rule['id']}")
            assert stored.json() == rule | {"is_active": rule == unrelated}
        assert (await client.get(balance_path)).json() == balance
        assert (await client.get(history_path)).json() == history_before.json()
        async with financial_engine.connect() as connection:
            for fact, previous in before.items():
                assert await snapshot(connection, fact) == previous

    await _create_rule(client, other_category, 10)
    blocked = await client.patch(first_path, json={"is_active": True}, headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "rule_priority_conflict"
    assert (await client.get(first_path)).json() == first | {"is_active": False}
    enabled = await client.patch(
        f"{RULES}/{second['id']}", json={"is_active": True}, headers=headers
    )
    assert enabled.status_code == 200
    assert enabled.json() == second
    repeated = await client.post(f"{detail}/restore", headers=headers)
    assert repeated.json() == category
    assert (await client.get(f"{RULES}/{second['id']}")).json() == second


async def test_category_restore_checks_normalized_name_in_its_scope(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = category_clients
    created = await _create(client, "Straße")
    detail = created.headers["location"]
    headers = _write_headers(client)
    archived = await client.post(f"{detail}/archive", headers=headers)
    assert archived.status_code == 200
    replacement = await _create(client, " STRASSE ")
    assert replacement.status_code == 201
    assert (await _create(client, "strasse", kind="income")).status_code == 201
    assert (await _create(other, "strasse")).status_code == 201

    conflict = await client.post(f"{detail}/restore", headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "conflict"
    assert conflict.headers["cache-control"] == "no-store"
    assert (await client.get(detail)).json() == archived.json()
    replacement_detail = replacement.headers["location"]
    assert (await client.get(replacement_detail)).json() == replacement.json()

    renamed = await client.patch(
        replacement_detail, json={"name": "Replacement"}, headers=headers
    )
    assert renamed.status_code == 200
    restored = await client.post(f"{detail}/restore", headers=headers)
    assert restored.status_code == 200
    assert restored.json() == created.json()


async def test_category_restore_serializes_with_creation_of_same_name(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, _ = category_clients
    created = await _create(client, "Racing name")
    detail = created.headers["location"]
    headers = _write_headers(client)
    archived = await client.post(f"{detail}/archive", headers=headers)
    assert archived.status_code == 200
    restored, replacement = await asyncio.gather(
        client.post(f"{detail}/restore", headers=headers),
        _create(client, "Racing name"),
    )
    if restored.status_code == 200:
        expected = created.json()
        assert replacement.status_code == 409
        assert replacement.json()["error"]["code"] == "conflict"
    else:
        expected = archived.json()
        assert replacement.status_code == 201 and restored.status_code == 409
        assert restored.json()["error"]["code"] == "conflict"
    assert (await client.get(detail)).json() == expected
    active = replacement.json() if replacement.status_code == 201 else expected
    assert [
        item
        for item in (await client.get(CATEGORIES)).json()["items"]
        if item["name"] == "Racing name" and item["archived_at"] is None
    ] == [active]


async def test_category_archive_serializes_with_rule_activation(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, _ = category_clients
    created = await _create(client, "Racing rule activation")
    detail = created.headers["location"]
    rule = await _create_rule(client, created.json()["id"], 10, active=False)
    path = f"{RULES}/{rule['id']}"
    headers = _write_headers(client)
    archived, activated = await asyncio.gather(
        client.post(f"{detail}/archive", headers=headers),
        client.patch(path, json={"is_active": True}, headers=headers),
    )
    assert archived.status_code == 200 and archived.json()["archived_at"] is not None
    if activated.status_code == 200:
        assert activated.json() == rule | {"is_active": True}
    else:
        assert activated.status_code == 409
        assert activated.json()["error"]["code"] == "rule_category_archived"
    assert (await client.get(detail)).json() == archived.json()
    assert (await client.get(path)).json() == rule


@pytest.mark.parametrize(
    ("sqlstate", "always_fail"), [("40P01", False), ("40001", True)]
)
async def test_category_archive_and_rule_disabling_roll_back_together(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
    sqlstate: str,
    always_fail: bool,
) -> None:
    client, _ = category_clients
    created = await _create(client, "Rollback category archive")
    rule = await _create_rule(client, created.json()["id"], 10)
    detail = created.headers["location"]
    set_archive_state = CategoryRepository.set_archive_state
    prior_archives: list[datetime | None] = []

    async def fail_after_update(
        repository: CategoryRepository, category_id: UUID, *, archive: bool
    ) -> Category:
        before = await repository.get_category(category_id)
        assert before is not None
        prior_archives.append(before.archived_at)
        category = await set_archive_state(repository, category_id, archive=archive)
        session = async_object_session(category)
        assert session is not None
        active = await session.scalar(
            select(CategorizationRule.is_active).where(
                CategorizationRule.id == UUID(rule["id"])
            )
        )
        assert active is False
        if len(prior_archives) == 1 or always_fail:
            await session.execute(
                text(
                    f"DO $$ BEGIN RAISE SQLSTATE '{sqlstate}' USING MESSAGE = 'private'; END $$"
                )
            )
        return category

    monkeypatch.setattr(CategoryRepository, "set_archive_state", fail_after_update)
    response = await client.post(f"{detail}/archive", headers=_write_headers(client))
    assert prior_archives == [None, None]
    stored = (await client.get(f"{RULES}/{rule['id']}")).json()
    if always_fail:
        assert response.status_code == 500
        assert response.json()["error"]["code"] == "internal_error"
        assert "private" not in response.text
        assert (await client.get(detail)).json() == created.json()
        assert stored == rule
    else:
        assert response.status_code == 200
        assert response.json()["archived_at"] is not None
        assert (await client.get(detail)).json() == response.json()
        assert stored == rule | {"is_active": False}


async def test_rules_can_change_target_and_activity_without_rewriting_history(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = category_clients
    category_id = (await _create(client, "Synthetic expense")).json()["id"]
    income_id = (await _create(client, "Synthetic income", kind="income")).json()["id"]
    headers = _write_headers(client)
    created = await client.post(
        RULES,
        json={
            "category_id": category_id,
            "pattern": "  Cafe\u0301\t\u00a0 10%  ",
            "priority": 1,
        },
        headers=headers,
    )
    assert created.status_code == 201
    original = created.json()
    url = created.headers["location"]
    assert url == f"{RULES}/{original['id']}"
    assert original == {
        "id": original["id"],
        "category_id": category_id,
        "pattern": "Café 10%",
        "priority": 1,
        "is_active": True,
        "created_at": original["created_at"],
    }
    assert datetime.fromisoformat(original["created_at"]).tzinfo == UTC
    response = await client.get(url)
    assert response.json() == original
    assert response.headers["cache-control"] == "no-store"

    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            select(Category.user_id).where(Category.id == UUID(category_id))
        )
        assert isinstance(owner, UUID)
        accepted = await book(connection, owner=owner)
        fact = accepted.facts[0]
        await classify(
            connection,
            accepted,
            fact,
            kind="set_category",
            changes={
                "category_id": UUID(category_id),
                "category_origin": "rule",
                "categorization_rule_id": UUID(original["id"]),
            },
        )
        before = await snapshot(connection, fact)

    reprioritized = await client.patch(
        PRIORITIES,
        json={"items": [{"rule_id": original["id"], "priority": 20}]},
        headers=headers,
    )
    assert reprioritized.status_code == 200
    original |= {"priority": 20}
    assert reprioritized.json() == {"items": [original]}

    changes = {"category_id": income_id, "pattern": "Straße", "is_active": False}
    for _ in range(2):
        edited = await client.patch(url, json=changes, headers=headers)
        assert edited.status_code == 200
        assert edited.json() == original | changes
    assert (await client.get(url)).json() == original | changes
    enabled = await client.patch(url, json={"is_active": True}, headers=headers)
    assert enabled.json() == original | changes | {"is_active": True}
    async with financial_engine.connect() as connection:
        assert await snapshot(connection, fact) == before


async def test_rule_activity_changes_matching_for_the_owner_and_kind(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = category_clients
    owner = UUID((await client.get(f"{AUTH}/me")).json()["id"])
    other_owner = UUID((await other.get(f"{AUTH}/me")).json()["id"])
    sessions = create_session_factory(financial_engine)
    description = "Payment for synthetic pattern"

    async def create_match(
        client: httpx.AsyncClient, name: str, priority: int, *, kind: str = "expense"
    ) -> RuleMatch:
        category = await _create(client, name, kind=kind)
        assert category.status_code == 201
        category_id = category.json()["id"]
        rule = await _create_rule(client, category_id, priority)
        return RuleMatch(category_id=UUID(category_id), rule_id=UUID(rule["id"]))

    async def find_match(user_id: UUID, kind: TransactionKind) -> RuleMatch | None:
        async with sessions() as session, transaction(session, read_only_snapshot=True):
            rules = await load_matching_rules(session, user_id=user_id)
        return find_first_match(rules, kind=kind, description=description)

    async def set_activity(rule: RuleMatch, *, is_active: bool) -> None:
        response = await client.patch(
            f"{RULES}/{rule.rule_id}",
            json={"is_active": is_active},
            headers=_write_headers(client),
        )
        assert response.status_code == 200
        assert response.json()["is_active"] is is_active

    fallback = await create_match(client, "Fallback expense", 20)
    primary = await create_match(client, "Primary expense", 10)
    income = await create_match(client, "Matching income", 5, kind="income")
    foreign = await create_match(other, "Foreign expense", 1)

    assert await find_match(owner, "expense") == primary

    await set_activity(primary, is_active=False)
    assert await find_match(owner, "expense") == fallback

    await set_activity(fallback, is_active=False)
    assert await find_match(owner, "expense") is None
    assert await find_match(owner, "income") == income
    assert await find_match(other_owner, "expense") == foreign

    await set_activity(primary, is_active=True)
    assert await find_match(owner, "expense") == primary


async def test_rules_list_is_scoped_and_priority_swap_is_atomic(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = category_clients
    response = await client.get(RULES)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"items": []}

    expense = (await _create(client, "Synthetic expense")).json()["id"]
    income = (await _create(client, "Synthetic income", kind="income")).json()["id"]
    foreign_category = (await _create(other, "Synthetic foreign category")).json()["id"]
    first = await _create_rule(client, expense, 20)
    second = await _create_rule(client, income, 10)
    disabled = await _create_rule(client, expense, 10, active=False)
    foreign = await _create_rule(other, foreign_category, 10)
    assert (await client.get(RULES)).json() == {
        "items": [*sorted((second, disabled), key=lambda rule: rule["id"]), first]
    }

    body = {
        "items": [
            {"rule_id": first["id"], "priority": 10},
            {"rule_id": second["id"], "priority": 20},
            {"rule_id": disabled["id"], "priority": 20},
        ]
    }
    tied = (second | {"priority": 20}, disabled | {"priority": 20})
    expected = {
        "items": [first | {"priority": 10}, *sorted(tied, key=lambda rule: rule["id"])]
    }
    for _ in range(2):
        response = await client.patch(
            PRIORITIES, json=body, headers=_write_headers(client)
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == expected

    assert (await client.get(RULES)).json() == expected
    assert (await other.get(RULES)).json() == {"items": [foreign]}


async def test_priority_batch_rejects_conflicting_or_unowned_rules_without_changes(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = category_clients
    expense = (await _create(client, "Synthetic expense")).json()["id"]
    income = (await _create(client, "Synthetic income", kind="income")).json()["id"]
    foreign_category = (await _create(other, "Synthetic foreign category")).json()["id"]
    first = await _create_rule(client, expense, 10)
    second = await _create_rule(client, expense, 20)
    third = await _create_rule(client, income, 30)
    foreign = await _create_rule(other, foreign_category, 10)
    first_change = {"rule_id": first["id"], "priority": 40}
    not_found = []
    for rule_id, priority, status in (
        (second["id"], 30, 409),
        (second["id"], 40, 409),
        (foreign["id"], 50, 404),
        (str(uuid4()), 50, 404),
    ):
        response = await client.patch(
            PRIORITIES,
            json={"items": [first_change, {"rule_id": rule_id, "priority": priority}]},
            headers=_write_headers(client),
        )
        assert response.status_code == status
        if status == 404:
            assert response.json()["error"]["code"] == "not_found"
            not_found.append(response.json())
        else:
            assert response.json()["error"]["code"] == "rule_priority_conflict"
        assert (await client.get(RULES)).json() == {"items": [first, second, third]}
    assert not_found[0] == not_found[1]
    assert (await other.get(RULES)).json() == {"items": [foreign]}


async def test_priority_batch_validates_access_before_reading_the_body(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, _ = category_clients
    category = (await _create(client, "Synthetic expense")).json()["id"]
    rule = await _create_rule(client, category, 10)
    item = {"rule_id": rule["id"], "priority": 2147483647}
    headers = _write_headers(client)

    for body, path in (
        ({"items": []}, ["items"]),
        ({"items": [item, item | {"priority": 1}]}, ["items"]),
        ({"items": [item], "private-key": True}, []),
        ({"items": [item | {"private-key": True}]}, ["items", 0]),
        ({"items": [item | {"rule_id": "invalid"}]}, ["items", 0, "rule_id"]),
        *(
            ({"items": [item | {"priority": value}]}, ["items", 0, "priority"])
            for value in (0, -1, 2147483648, 1.0, 1.5, True, "1", None)
        ),
    ):
        response = await client.patch(PRIORITIES, json=body, headers=headers)
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == "validation_error"
        assert error["fields"][0]["path"] == path
        assert "private-key" not in response.text

    for access, status in (({}, 403), ({"Origin": ORIGIN}, 403), (headers, 400)):
        response = await client.patch(
            PRIORITIES,
            content=b"{",
            headers=access | {"Content-Type": "application/json"},
        )
        assert response.status_code == status
        assert response.headers["cache-control"] == "no-store"
    response = await client.patch(PRIORITIES, content=b"{}", headers=headers)
    assert response.status_code == 415
    assert (await client.get(RULES)).json() == {"items": [rule]}

    response = await client.patch(PRIORITIES, json={"items": [item]}, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"items": [rule | {"priority": 2147483647}]}
    client.cookies.clear()
    for method, route in (("GET", RULES), ("PATCH", PRIORITIES)):
        response = await client.request(method, route, headers=headers, content=b"{")
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("activate", [False, True])
async def test_concurrent_rule_writes_serialize_priority_changes(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient], activate: bool
) -> None:
    client, _ = category_clients
    category = (await _create(client, "Synthetic expense")).json()["id"]
    first = await _create_rule(client, category, 10)
    second = await _create_rule(
        client, category, 30 if activate else 20, active=not activate
    )
    headers = _write_headers(client)
    first_write = client.patch(
        PRIORITIES,
        json={"items": [{"rule_id": first["id"], "priority": 30}]},
        headers=headers,
    )
    if activate:
        second_write = client.patch(
            f"{RULES}/{second['id']}", json={"is_active": True}, headers=headers
        )
    else:
        second_write = client.patch(
            PRIORITIES,
            json={"items": [{"rule_id": second["id"], "priority": 30}]},
            headers=headers,
        )

    results = await asyncio.gather(first_write, second_write)
    assert sorted(result.status_code for result in results) == [200, 409]
    if results[0].status_code == 200:
        conflict = results[1]
        expected = [first | {"priority": 30}, second]
    else:
        conflict = results[0]
        expected = [first, second | {"priority": 30, "is_active": True}]
    assert conflict.json()["error"]["code"] == "rule_priority_conflict"
    assert (await client.get(RULES)).json() == {
        "items": sorted(expected, key=lambda rule: (rule["priority"], rule["id"]))
    }


async def test_rule_priority_conflicts_are_scoped_and_atomic(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = category_clients
    expense = (await _create(client, "Synthetic expense")).json()["id"]
    income = (await _create(client, "Synthetic income", kind="income")).json()["id"]
    foreign = (await _create(other, "Synthetic expense")).json()["id"]
    headers = _write_headers(client)
    payload = {"pattern": "Same", "priority": 2147483647}
    requested = {"category_id": expense, "is_active": False} | payload
    created, duplicate = [
        await client.post(RULES, json=requested, headers=headers) for _ in range(2)
    ]
    assert created.status_code == duplicate.status_code == 201
    urls = [response.headers["location"] for response in (created, duplicate)]
    results = await asyncio.gather(
        *(
            client.patch(
                url, json={"is_active": True, "category_id": income}, headers=headers
            )
            for url in urls
        )
    )
    statuses = [result.status_code for result in results]
    assert sorted(statuses) == [200, 409]
    winner = statuses.index(200)
    loser = statuses.index(409)
    assert results[loser].json()["error"]["code"] == "rule_priority_conflict"
    assert (await client.get(urls[loser])).json() == (created, duplicate)[loser].json()

    for actor, target, status in ((client, expense, 409), (other, foreign, 201)):
        result = await actor.post(
            RULES,
            json=payload | {"category_id": target},
            headers=_write_headers(actor),
        )
        assert result.status_code == status
    disabled = await client.patch(
        urls[winner], json={"is_active": False}, headers=headers
    )
    assert disabled.status_code == 200
    assert (
        await client.patch(urls[loser], json={"is_active": True}, headers=headers)
    ).status_code == 200


async def test_rule_targets_respect_owner_and_archive_state(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = category_clients
    category_id = (await _create(client, "Synthetic active")).json()["id"]
    archived_id = (await _create(client, "Synthetic archived")).json()["id"]
    foreign_id = (await _create(other, "Synthetic foreign")).json()["id"]
    async with financial_engine.begin() as connection:
        await connection.execute(
            update(Category)
            .where(Category.id == UUID(archived_id))
            .values(archived_at=func.clock_timestamp())
        )
    headers = _write_headers(client)
    payload = {"pattern": "x", "priority": 10}
    absent_id = str(uuid4())
    create_errors = []
    for target in (foreign_id, absent_id):
        response = await client.post(
            RULES, json=payload | {"category_id": target}, headers=headers
        )
        assert response.status_code == 404
        create_errors.append(response.json())
    assert create_errors[0] == create_errors[1]
    response = await client.post(
        RULES, json=payload | {"category_id": archived_id}, headers=headers
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "rule_category_archived"
    inactive = await client.post(
        RULES,
        json=payload | {"category_id": archived_id, "is_active": False},
        headers=headers,
    )
    assert inactive.status_code == 201
    url = inactive.headers["location"]
    blocked = await client.patch(
        url, json={"pattern": "different", "is_active": True}, headers=headers
    )
    assert blocked.status_code == 409
    assert blocked.json() == response.json()
    assert (await client.get(url)).json() == inactive.json()
    for method, data in (("GET", {}), ("PATCH", {"pattern": "different"})):
        foreign = await other.request(
            method, url, headers=_write_headers(other), json=data or None
        )
        missing = await other.request(
            method,
            f"{RULES}/{absent_id}",
            headers=_write_headers(other),
            json=data or None,
        )
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json()
    for target in (foreign_id, absent_id):
        patch = await client.patch(url, json={"category_id": target}, headers=headers)
        assert patch.status_code == 404
        assert patch.json() == create_errors[0]
    enabled = await client.patch(
        url, json={"category_id": category_id, "is_active": True}, headers=headers
    )
    assert enabled.status_code == 200
    assert enabled.json()["is_active"]


async def test_rule_http_access_order_and_strict_validation(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, _ = category_clients
    category_id = (await _create(client, "Synthetic expense")).json()["id"]
    payload = {"category_id": category_id, "pattern": "ß" * 200, "priority": 1}
    headers = _write_headers(client)
    created = await client.post(RULES, json=payload, headers=headers)
    assert created.status_code == 201
    assert created.json()["pattern"] == payload["pattern"]
    url = created.headers["location"]
    validation_cases = (
        [
            (RULES, payload | {"priority": value}, ["priority"])
            for value in (0, -1, 2147483648, 1.0, 1.5, True, "1")
        ]
        + [
            (url, {"pattern": value}, ["pattern"])
            for value in ("", " \t\u00a0", "x" * 201, "a\x00b", "a\ud800b", None)
        ]
        + [
            (url, {}, []),
            (url, {"priority": 1}, []),
            (url, {"hidden-key": "hidden-value"}, []),
            (url, {"is_active": 1}, ["is_active"]),
            (url, {"is_active": None}, ["is_active"]),
            (url, {"category_id": None}, ["category_id"]),
            (RULES, payload | {"category_id": "bad-id"}, ["category_id"]),
        ]
    )
    for target, body, path in validation_cases:
        response = await client.request(
            "POST" if target == RULES else "PATCH",
            target,
            content=json.dumps(body),
            headers=headers | {"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert response.json()["error"]["fields"][0]["path"] == path
        assert response.headers["cache-control"] == "no-store"
        assert "hidden-" not in response.text
    for access, status in (({}, 403), ({"Origin": ORIGIN}, 403), (headers, 400)):
        response = await client.patch(
            url, content=b"{", headers=access | {"Content-Type": "application/json"}
        )
        assert response.status_code == status
        assert response.headers["cache-control"] == "no-store"
    response = await client.patch(url, content=b"{}", headers=headers)
    assert response.status_code == 415
    assert (await client.get(f"{RULES}/bad-id")).status_code == 422
    assert (await client.get(url)).json() == created.json()
    client.cookies.clear()
    for method, target in (("GET", url), ("POST", RULES), ("PATCH", url)):
        response = await client.request(method, target, headers=headers, content=b"{")
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"


async def test_existing_disabled_rule_can_be_repaired_and_enabled(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = category_clients
    category_id = UUID((await _create(client, "Synthetic expense")).json()["id"])
    rule_id = uuid4()
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            select(Category.user_id).where(Category.id == category_id)
        )
        await connection.execute(
            insert(CategorizationRule).values(
                id=rule_id,
                user_id=owner,
                category_id=category_id,
                pattern=" \t",
                priority=10,
                is_active=False,
            )
        )
    url = f"{RULES}/{rule_id}"
    headers = _write_headers(client)
    original = await client.get(url)
    assert original.status_code == 200
    rejected = await client.patch(url, json={"is_active": True}, headers=headers)
    assert rejected.status_code == 422
    assert rejected.json()["error"]["fields"][0]["path"] == ["pattern"]
    assert (await client.get(url)).json() == original.json()
    enabled = await client.patch(
        url, json={"pattern": "Example", "is_active": True}, headers=headers
    )
    assert enabled.status_code == 200
    assert enabled.json() == original.json() | {"pattern": "Example", "is_active": True}


@pytest.mark.parametrize(
    ("sqlstate", "always_fail"), [("40P01", False), ("40001", True)]
)
async def test_rule_write_retries_once_after_rollback(
    category_clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    sqlstate: str,
    always_fail: bool,
) -> None:
    client, _ = category_clients
    category_id = (await _create(client, "Synthetic expense")).json()["id"]
    create_rule = CategorizationRuleRepository.create_rule
    attempts: list[UUID] = []

    async def create_with_failure(
        repository: CategorizationRuleRepository,
        *,
        category_id: UUID,
        pattern: str,
        priority: int,
        is_active: bool,
    ) -> CategorizationRule:
        rule = await create_rule(
            repository,
            category_id=category_id,
            pattern=pattern,
            priority=priority,
            is_active=is_active,
        )
        attempts.append(rule.id)
        if len(attempts) == 1 or always_fail:
            session = async_object_session(rule)
            assert session is not None
            await session.execute(
                text(
                    f"DO $$ BEGIN RAISE SQLSTATE '{sqlstate}' USING MESSAGE = 'private'; END $$"
                )
            )
        return rule

    monkeypatch.setattr(
        CategorizationRuleRepository, "create_rule", create_with_failure
    )
    response = await client.post(
        RULES,
        json={"category_id": category_id, "pattern": "Example", "priority": 10},
        headers=_write_headers(client),
    )
    assert len(attempts) == 2
    async with financial_engine.connect() as connection:
        stored = list(await connection.scalars(select(CategorizationRule.id)))
    if always_fail:
        assert response.status_code == 500
        assert response.json()["error"]["code"] == "internal_error"
        assert "private" not in response.text
        assert stored == []
    else:
        assert response.status_code == 201
        assert stored == [UUID(response.json()["id"])] == attempts[1:]
