"""Import preview through HTTP and the production PostgreSQL constraints."""

import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from financeiq.db.errors import DatabaseError
from financeiq.db.financial_actions import insert_financial_action
from financeiq.db.session import create_session_factory, transaction
from financeiq.main import create_app
from financeiq.modules.auth.dependencies import CSRF_COOKIE, CSRF_HEADER
from financeiq.modules.imports import cancellation as cancellation_service
from financeiq.modules.imports import cleanup as import_cleanup
from financeiq.modules.imports import confirm as confirmation_service
from financeiq.modules.imports import preview, staging
from financeiq.modules.imports import router as import_router
from financeiq.modules.imports.lifecycle_repository import purge_attempt
from financeiq.modules.imports.models import ImportAttempt
from financeiq.modules.imports.preview_repository import (
    AttemptView,
    PreviewConflict,
    PreviewNotFound,
    accept_attempt,
    persist_mapping_choices,
)
from financeiq.modules.imports.preview_schemas import ConfirmImportRequest, Preview
from financeiq.modules.imports.upload import (
    ImportAdmission,
    ReceivedWorkbook,
    WorkbookStorage,
    receive_workbook,
)
from financeiq.modules.imports.xlsx_parser import parse_workbook
from financeiq.modules.imports.xlsx_supervisor import ParseFailure, ParseWorkerError
from financeiq.modules.imports.xlsx_types import (
    ParserIssue,
    WorkbookEvent,
    WorkbookSummary,
)
from financeiq.modules.transactions.service import exclude_imported_facts
from tests.support.financial import (
    archive_account,
    book,
    cancel,
    classify,
    confirmation,
    linked_book,
    snapshot,
    transfer,
)
from tests.support.money_manager_xlsx import (
    CASES,
    build_workbook,
    workbook_with_repeated_purchases,
    workbook_with_shifted_dates,
)
from tests.support.postgres import TestPostgres

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]
IMPORTS = "/api/v1/imports"
ORIGIN = "https://test"


@pytest_asyncio.fixture
async def clients(
    runtime_postgres: TestPostgres,
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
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
    app.state.import_storage = WorkbookStorage(tmp_path / "imports")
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
        async with asyncio.timeout(5):
            await app.state.import_cleanup_ready.wait()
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


async def upload(
    client: httpx.AsyncClient, case: str | bytes, *, path: str = IMPORTS
) -> httpx.Response:
    return await client.post(
        path,
        headers=headers(client),
        files={
            "file": (
                "sample.xlsx",
                build_workbook(case) if isinstance(case, str) else case,
            )
        },
    )


async def test_abandon_and_retry_keep_identity_and_close_the_old_preview(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = clients
    target = UUID(await account(client, "Main"))
    path, published, _ = await map_workbook(client, target)
    attempt = path.removesuffix("/preview")
    retry = f"{attempt}/retry"
    abandon = f"{attempt}/abandon"
    assert (await upload(other, "approved", path=retry)).status_code == 404
    assert (await other.post(abandon, headers=headers(other))).status_code == 404
    assert (await upload(client, "approved", path=retry)).status_code == 409
    stopped = await client.post(abandon, headers=headers(client))
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "abandoned"
    assert stopped.json()["preview_digest"] is None
    assert (
        await client.post(abandon, headers=headers(client))
    ).json() == stopped.json()
    assert (await client.get(path + "/rows")).status_code == 409
    assert (await upload(client, "approved")).json() == stopped.json()
    wrong_file = await upload(client, "empty_workbook", path=retry)
    assert wrong_file.status_code == 409
    assert wrong_file.json()["error"]["code"] == "import_file_mismatch"

    restarted = await upload(client, "approved", path=retry)
    assert restarted.status_code == 201, restarted.text
    fresh = Preview.model_validate(restarted.json())
    assert fresh.batch_id == published.batch_id
    assert fresh.attempt_id != published.attempt_id
    assert fresh.preview_digest != published.preview_digest
    assert fresh.expires_at > published.expires_at
    mappings = await client.get(restarted.headers["location"] + "/mappings")
    assert mappings.json()["items"]
    assert all(item["account_id"] is None for item in mappings.json()["items"])
    replay = await upload(client, "approved", path=retry)
    assert replay.status_code == 200
    assert replay.json() == restarted.json()
    denied = await client.post(
        confirm_url(path), headers=headers(client), json=confirm_payload(published)
    )
    assert denied.status_code == 409


async def test_worker_failure_is_visible_and_retryable(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = clients

    @asynccontextmanager
    async def stalled(
        workbook: ReceivedWorkbook, *, deadline: float
    ) -> AsyncIterator[AsyncIterator[WorkbookEvent]]:
        raise ParseWorkerError(ParseFailure.TIMEOUT)
        yield

    with monkeypatch.context() as patch:
        patch.setattr(staging, "parse_received_workbook", stalled)
        failure = await upload(client, "approved")
    assert failure.status_code == 503
    assert failure.json()["error"]["code"] == "parse_timeout"
    repeated = await upload(client, "approved")
    assert repeated.status_code == 200
    assert repeated.json()["status"] == "rejected"
    assert repeated.json()["issue"]["code"] == "parse_timeout"
    path = repeated.headers["location"].removesuffix("/preview")
    history = await client.get(path)
    assert history.json()["source_row_count"] is None
    assert history.json()["movement_count"] is None
    restarted = await upload(client, "approved", path=f"{path}/retry")
    assert restarted.status_code == 201
    assert restarted.json()["status"] == "preview"


async def test_retry_reuses_one_of_three_slots_until_cleanup(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    client, _ = clients
    for case in ("approved", "empty_workbook", "future_date"):
        response = await upload(client, case)
        assert response.status_code == 201
    first = await upload(client, "empty_workbook")
    attempt = first.headers["location"].removesuffix("/preview")
    restarted = await upload(client, "empty_workbook", path=f"{attempt}/retry")
    assert restarted.status_code == 201
    assert restarted.json()["issue"]["code"] == "empty_workbook"
    again = restarted.headers["location"].removesuffix("/preview")
    assert (
        await client.post(f"{again}/abandon", headers=headers(client))
    ).status_code == 200
    fourth = workbook_with_shifted_dates(-1)
    refused = await upload(client, fourth)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "import_content_limit"
    assert await import_cleanup.clean_imports_once(
        create_session_factory(financial_engine),
        ImportAdmission(),
        WorkbookStorage(tmp_path / "cleanup"),
    )
    assert (await upload(client, fourth)).status_code == 201
    refused = await upload(client, "empty_workbook", path=f"{again}/retry")
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "import_content_limit"


async def test_cleanup_retries_rollback_and_keeps_accepted_and_cancelled_history(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = clients
    account_id = UUID(await account(client, "Retention"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": account_id}
        )
        assert isinstance(owner, UUID)
        accepted = await book(connection, owner=owner, account=account_id)
        linked = await linked_book(connection, accepted)
        cancellation = await cancel(connection, linked)
        expired = await book(connection, owner=owner, account=account_id, accept=False)
        discarded = await book(
            connection, owner=owner, account=account_id, accept=False
        )
        await connection.execute(
            text("UPDATE import_attempts SET status='abandoned' WHERE id=:id"),
            {"id": discarded.attempt},
        )

    async def contents(identity: UUID) -> tuple[object, ...]:
        async with financial_engine.connect() as connection:
            row = await connection.execute(
                text("""
                    SELECT status, content_present, content_purged_at IS NOT NULL,
                        (SELECT count(*) FROM import_rows WHERE attempt_id=p.id),
                        (SELECT count(*) FROM import_movements WHERE attempt_id=p.id),
                        (SELECT count(*) FROM import_account_mappings WHERE attempt_id=p.id)
                    FROM import_attempts p WHERE p.id=:id
                """),
                {"id": identity},
            )
            return tuple(row.one())

    accepted_before, linked_before = (
        await contents(accepted.attempt),
        await contents(linked.attempt),
    )
    path = f"{IMPORTS}/attempts/{linked.attempt}"
    saved = (await client.get(path)).json()
    assert saved["cancellation_id"] == str(cancellation)
    assert saved["accepted_result"]["movements"][0]["decision"] == "link"
    cleanup_args = (
        create_session_factory(financial_engine),
        ImportAdmission(),
        WorkbookStorage(tmp_path / "cleanup"),
    )
    expired_before = await contents(expired.attempt)

    async def fail_one(session: AsyncSession, attempt: ImportAttempt) -> None:
        await purge_attempt(session, attempt)
        if attempt.id == expired.attempt:
            raise DatabaseError()

    with monkeypatch.context() as patch:
        patch.setattr(import_cleanup, "purge_attempt", fail_one)
        assert not await import_cleanup.clean_imports_once(*cleanup_args)
    assert await contents(expired.attempt) == expired_before
    assert await contents(discarded.attempt) == ("abandoned", False, True, 0, 0, 0)
    assert await import_cleanup.clean_imports_once(*cleanup_args)
    assert await import_cleanup.clean_imports_once(*cleanup_args)
    assert await contents(expired.attempt) == ("expired", False, True, 0, 0, 0)
    assert await contents(accepted.attempt) == accepted_before
    assert await contents(linked.attempt) == linked_before
    assert (await client.get(path)).json() == saved


async def test_cleanup_purges_a_maximum_size_attempt_in_one_pass(
    financial_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    async with financial_engine.begin() as connection:
        staged = await book(
            connection, ("-1.00", "1.00"), accept=False, transfer_row=True
        )
        await connection.execute(
            text("""
                WITH rows AS (
                    INSERT INTO import_rows(id,user_id,attempt_id,sheet_name,row_number)
                    SELECT gen_random_uuid(),:owner,:attempt,'Переводы',n
                    FROM generate_series(4,10002) AS n
                    RETURNING id,user_id,attempt_id
                )
                INSERT INTO import_movements(
                    id,user_id,attempt_id,row_id,mapping_id,side,account_id,amount
                )
                SELECT gen_random_uuid(),r.user_id,r.attempt_id,r.id,m.mapping_id,
                    m.side,m.account_id,m.amount
                FROM rows r CROSS JOIN import_movements m
                WHERE m.user_id=:owner AND m.attempt_id=:attempt
            """),
            {"owner": staged.owner, "attempt": staged.attempt},
        )
    assert await import_cleanup.clean_imports_once(
        create_session_factory(financial_engine),
        ImportAdmission(),
        WorkbookStorage(tmp_path / "cleanup"),
    )
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM import_rows")) == 0
        assert (
            await connection.scalar(text("SELECT count(*) FROM import_movements")) == 0
        )
        assert await connection.scalar(text("SELECT count(*) FROM import_batches")) == 1
        assert await connection.scalar(
            text("SELECT NOT content_present FROM import_attempts WHERE id=:id"),
            {"id": staged.attempt},
        )


async def test_restart_gates_upload_and_retry_before_reading_body(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, _ = clients
    response = await upload(client, "empty_workbook")
    attempt = response.headers["location"].removesuffix("/preview")
    release = asyncio.Event()

    async def delayed(
        factory: async_sessionmaker[AsyncSession],
        admission: ImportAdmission,
        storage: WorkbookStorage,
        ready: asyncio.Event,
    ) -> None:
        await release.wait()
        await import_cleanup.run_import_cleanup(factory, admission, storage, ready)

    monkeypatch.setattr("financeiq.main.run_import_cleanup", delayed)
    app = create_app()
    app.state.import_storage = WorkbookStorage(tmp_path / "restart")

    async def body() -> AsyncIterator[bytes]:
        pytest.fail("The upload body was read before startup cleanup.")
        yield b""

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 12345)),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
            cookies=client.cookies,
        ) as restarted,
    ):
        for path in (IMPORTS, f"{attempt}/retry"):
            denied = await restarted.post(
                path, headers=headers(restarted), content=body()
            )
            assert denied.status_code == 503
            assert denied.json()["error"]["code"] == "import_cleanup_pending"
        assert (await restarted.get("/api/v1/health")).status_code == 200
        assert (await restarted.get(attempt)).status_code == 200
        release.set()
        async with asyncio.timeout(5):
            await app.state.import_cleanup_ready.wait()
        assert (
            await upload(restarted, "empty_workbook", path=f"{attempt}/retry")
        ).status_code == 201


async def account(client: httpx.AsyncClient, name: str) -> str:
    response = await client.post(
        "/api/v1/accounts", json={"name": name}, headers=headers(client)
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def verify_preview(
    engine: AsyncEngine,
    owner: UUID,
    published: Preview,
    *,
    confirm_source: bool = True,
) -> preview.VerifiedImportPlan:
    assert published.preview_digest is not None
    assert published.preview_version is not None
    async with create_session_factory(engine)() as session, transaction(session):
        result = await preview.verify_confirm_preview(
            session,
            user_id=owner,
            attempt_id=published.attempt_id,
            expected_preview_version=published.preview_version,
            preview_digest=published.preview_digest,
            confirm_source=confirm_source,
            deadline=monotonic() + 10,
        )
        assert isinstance(result, preview.VerifiedImportPlan)
        return result


async def map_workbook(
    client: httpx.AsyncClient, target: UUID, case: str | bytes = "approved"
) -> tuple[str, Preview, list[dict[str, str]]]:
    response = await upload(client, case)
    assert response.status_code == 201, response.text
    return await map_uploaded_workbook(client, target, response)


async def map_uploaded_workbook(
    client: httpx.AsyncClient, target: UUID, response: httpx.Response
) -> tuple[str, Preview, list[dict[str, str]]]:
    path = response.headers["location"]
    mappings = [
        {"mapping_id": item["mapping_id"], "account_id": str(target)}
        for item in (await client.get(f"{path}/mappings")).json()["items"]
    ]
    mapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": response.json()["preview_version"],
            "mappings": mappings,
        },
    )
    assert mapped.status_code == 200, mapped.text
    return path, Preview.model_validate(mapped.json()), mappings


def confirm_url(path: str) -> str:
    return path.removesuffix("/preview") + "/confirm"


def confirm_payload(published: Preview) -> dict[str, object]:
    return {
        "expected_preview_version": published.preview_version,
        "preview_digest": published.preview_digest,
        "confirm_source": True,
    }


@pytest.mark.parametrize(
    "mode", ["separate", "combined", "partial", "legacy", "remove"]
)
async def test_transfer_consent_applies_only_to_the_reviewed_fact(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    mode: str,
) -> None:
    client, _ = clients
    main = UUID(await account(client, "Transfer source"))
    savings = await account(client, "Transfer destination")
    uploaded = await upload(client, "approved")
    assert uploaded.status_code == 201, uploaded.text
    path = uploaded.headers["location"]
    rows = (await client.get(path + "/rows")).json()["items"]
    pair = next(row["movements"] for row in rows if len(row["movements"]) == 2)
    outgoing, incoming = (
        next(move for move in pair if move["side"] == side)
        for side in ("outgoing", "incoming")
    )
    expense = next(row for row in rows if row["sheet"] == "Расходы")
    unrelated = expense["movements"][0]
    category_response = await client.post(
        "/api/v1/categories",
        headers=headers(client),
        json={"kind": "expense", "name": "Reviewed category"},
    )
    assert category_response.status_code == 201, category_response.text
    category_id = UUID(category_response.json()["id"])
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": main}
        )
        prior = await book(
            connection,
            (outgoing["amount"], outgoing["amount"]),
            owner=owner,
            account=main,
            occurred_on=outgoing["occurred_on"],
        )
        first, second = prior.facts
        for fact in prior.facts:
            await classify(
                connection,
                prior,
                fact,
                kind="set_category",
                changes={"category_id": category_id, "category_origin": "manual"},
            )
        original_state = await snapshot(connection, second)
        action_count = await connection.scalar(
            text(
                "SELECT count(*) FROM financial_actions WHERE action_type='import_confirm'"
            )
        )
    mappings = [
        {
            "mapping_id": item["mapping_id"],
            "account_id": str(main)
            if item["source_account_name"] == "Демо: основной"
            else savings,
        }
        for item in (await client.get(path + "/mappings")).json()["items"]
    ]

    async def remap(version: int | None) -> Preview:
        mapped = await client.put(
            path + "/mappings",
            headers=headers(client),
            json={"expected_preview_version": version, "mappings": mappings},
        )
        assert mapped.status_code == 200, mapped.text
        return Preview.model_validate(mapped.json())

    published = await remap(uploaded.json()["preview_version"])

    async def patch(**changes: object) -> Preview:
        response = await client.patch(
            path + "/decisions",
            headers=headers(client),
            json={"expected_preview_version": published.preview_version, **changes},
        )
        assert response.status_code == 200, response.text
        return Preview.model_validate(response.json())

    async def confirm() -> httpx.Response:
        return await client.post(
            confirm_url(path), headers=headers(client), json=confirm_payload(published)
        )

    def link(fact: UUID) -> dict[str, str]:
        return {
            "movement_id": outgoing["movement_id"],
            "decision": "link",
            "fact_id": str(fact),
        }

    consent = {
        "movement_id": incoming["movement_id"],
        "selection": {
            "kind": "transfer",
            "own_accounts": True,
            "counterpart": {"movement_id": outgoing["movement_id"]},
            "clear_categories": True,
        },
    }
    expense_choice = {
        "movement_id": unrelated["movement_id"],
        "selection": {"kind": "expense"},
    }
    published = await patch(
        decisions=[link(first)], financial_decisions=[consent, expense_choice]
    )
    if mode == "legacy":
        async with financial_engine.begin() as connection:
            await connection.execute(
                text("""
                    UPDATE import_attempts
                    SET preview_plan = preview_plan - 'mapped_plan_version' - 'financial_approvals',
                        preview_version = preview_version + 1, preview_digest = :digest
                    WHERE id = :id
                """),
                {"id": published.attempt_id, "digest": b"\x02" * 32},
            )
        published = Preview.model_validate((await client.get(path)).json())
        denied = await confirm()
        assert denied.status_code == 409
        assert denied.json()["error"]["code"] == "stale_preview"
        published = await remap(published.preview_version)
        assert (await confirm()).status_code == 409
        published = await patch(financial_decisions=[expense_choice])
        assert (await confirm()).status_code == 409
        published = await patch(decisions=[link(second)], financial_decisions=[consent])
    elif mode == "combined":
        published = await patch(decisions=[link(second)], financial_decisions=[consent])
    else:
        if mode == "partial":
            rule = await client.post(
                "/api/v1/categorization-rules",
                headers=headers(client),
                json={
                    "category_id": str(category_id),
                    "pattern": expense["source_values"]["comment"],
                    "priority": 1,
                },
            )
            assert rule.status_code == 201, rule.text
        published = await patch(decisions=[link(second)])
        assert (await confirm()).status_code == 409
        if mode == "partial":
            published = await remap(published.preview_version)
            rows = (await client.get(path + "/rows")).json()["items"]
            assert {
                move["movement_id"]
                for row in rows
                for move in row["movements"]
                if move["proposal"]["financial_review_required"]
            } == {incoming["movement_id"], unrelated["movement_id"]}
            published = await patch(financial_decisions=[expense_choice])
        else:
            published = await patch(
                financial_decisions=[
                    {"movement_id": unrelated["movement_id"], "selection": None}
                ]
            )
        denied = await confirm()
        assert denied.status_code == 409, denied.text
        assert denied.json()["error"]["code"] == "preview_unavailable"
        assert published.summary is not None
        assert "review_financial_decisions" in published.summary.required_actions
        proposals = {
            move["movement_id"]: move["proposal"]
            for row in (await client.get(path + "/rows")).json()["items"]
            for move in row["movements"]
        }
        assert proposals[incoming["movement_id"]]["financial_review_required"]
        assert proposals[incoming["movement_id"]]["financial_effect"] is None
        assert not proposals[unrelated["movement_id"]]["financial_review_required"]
        async with financial_engine.connect() as connection:
            assert await snapshot(connection, second) == original_state
            assert (
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM financial_actions WHERE action_type='import_confirm'"
                    )
                )
                == action_count
            )
            assert (
                await connection.scalar(text("SELECT count(*) FROM transfer_links"))
                == 0
            )
        published = await patch(
            financial_decisions=[
                consent if mode != "remove" else consent | {"selection": None}
            ]
        )
    accepted = await confirm()
    assert accepted.status_code == 200, accepted.text
    async with financial_engine.connect() as connection:
        state = await snapshot(connection, second)
        if mode == "remove":
            assert state == original_state
        else:
            assert state["kind"] == "transfer"
            assert state["category_id"] is None
        assert (await snapshot(connection, first))["category_id"] == str(category_id)


async def test_confirm_and_replay_while_another_upload_uses_the_slot(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Main"))
    path, published, _ = await map_workbook(client, target)
    parsing = asyncio.Event()
    proceed = asyncio.Event()

    async def hold_staging(
        sessions: Callable[[], AsyncSession],
        workbook: ReceivedWorkbook,
        *,
        user_id: UUID,
        attempt_id: UUID,
        deadline: float,
    ) -> WorkbookSummary | ParserIssue:
        parsing.set()
        await proceed.wait()
        return await staging.stage_workbook(
            sessions,
            workbook,
            user_id=user_id,
            attempt_id=attempt_id,
            deadline=deadline,
        )

    monkeypatch.setattr(preview, "stage_workbook", hold_staging)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        uploading = tasks.create_task(upload(client, "unequal_transfer"))
        await parsing.wait()
        try:
            busy = await upload(client, "empty_workbook")
            assert busy.status_code == 429
            assert busy.json()["error"]["code"] == "import_busy"

            async def confirm(**changes: object) -> httpx.Response:
                return await client.post(
                    confirm_url(path),
                    headers=headers(client),
                    json=confirm_payload(published) | changes,
                )

            accepted = await confirm()
            assert accepted.status_code == 200, accepted.text
            assert (await confirm()).json() == accepted.json()
            assert (await client.get(path)).json() == accepted.json()
            assert (await confirm(preview_digest="00" * 32)).status_code == 409
            assert accepted.json()["accepted_result"]["inserted_count"] == 7
        finally:
            proceed.set()
    assert uploading.result().status_code == 201


async def test_approved_workbook_warnings_and_cash_flow_survive_cancel_and_retry(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Approved workbook"))

    async def active_total() -> tuple[int, Decimal]:
        async with financial_engine.connect() as connection:
            row = await connection.execute(
                text("""
                SELECT count(*), coalesce(sum(amount), 0)
                FROM transactions WHERE cancelled_by_id IS NULL
            """)
            )
            return cast(tuple[int, Decimal], row.tuples().one())

    async def submit(path: str, plan: Preview) -> httpx.Response:
        return await client.post(
            confirm_url(path), headers=headers(client), json=confirm_payload(plan)
        )

    async def movements(path: str) -> list[dict[str, object]]:
        return [
            move
            for row in (await client.get(path + "/rows")).json()["items"]
            for move in row["movements"]
        ]

    async def assert_preview_warnings(path: str, plan: Preview) -> None:
        assert plan.summary is not None
        warnings = [item.model_dump(mode="json") for item in plan.summary.warnings]
        summary_codes = [item["code"] for item in warnings]
        assert summary_codes.count("missing_category") == 1
        assert summary_codes.count("unclassified_movement") == 1
        assert [
            (item["code"], item["account_id"])
            for item in warnings
            if item["code"]
            in {"missing_confirmed_balance", "missing_history_confirmation"}
        ] == [
            ("missing_confirmed_balance", str(target)),
            ("missing_history_confirmation", str(target)),
        ]
        assert plan.summary.warning_row_count == 6
        assert (await client.get(path)).json() == plan.model_dump(mode="json")
        for move in await movements(path):
            proposal = cast(dict[str, object], move["proposal"])
            codes = {
                warning["code"]
                for warning in cast(list[dict[str, str]], proposal["warnings"])
            }
            assert ("missing_category" in codes) == (move["side"] == "single")
            assert ("unclassified_movement" in codes) == (move["side"] != "single")

    assert await active_total() == (0, Decimal("0"))
    path, plan, _ = await map_workbook(client, target)
    await assert_preview_warnings(path, plan)
    accepted = await submit(path, plan)
    assert accepted.status_code == 200, accepted.text
    first_result = accepted.json()["accepted_result"]
    assert [item["state"]["kind"] for item in first_result["classifications"]].count(
        "unclassified"
    ) == 2
    assert await active_total() == (7, Decimal("4089.75"))

    overlap, overlap_plan, _ = await map_workbook(client, target, "reordered_sheets")
    linked_facts = {
        move["movement_id"]: move["transaction_id"]
        for move in first_result["movements"]
    }
    original_rows = await movements(overlap)
    # Each movement in the reordered copy has one matching fact.
    links = []
    for move in original_rows:
        proposal = cast(dict[str, object], move["proposal"])
        group_id = proposal["match_group_id"]
        candidate_page = await client.get(
            f"{overlap}/matches/{group_id}",
            params={"movement_id": str(move["movement_id"])},
        )
        assert candidate_page.status_code == 200, candidate_page.text
        candidates = candidate_page.json()["items"]
        assert len(candidates) == 1
        assert candidates[0]["fact_id"] in linked_facts.values()
        links.append(
            {
                "movement_id": move["movement_id"],
                "decision": "link",
                "fact_id": candidates[0]["fact_id"],
            }
        )
    linked = await client.patch(
        overlap + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": overlap_plan.preview_version,
            "decisions": links,
        },
    )
    assert linked.status_code == 200, linked.text
    await assert_preview_warnings(overlap, Preview.model_validate(linked.json()))
    assert (
        await client.post(
            overlap.removesuffix("/preview") + "/abandon", headers=headers(client)
        )
    ).status_code == 200

    attempt = path.removesuffix("/preview")
    cancel_url = attempt + "/cancellation"
    cancellation = await client.get(cancel_url + "/preview")
    assert cancellation.status_code == 200, cancellation.text
    cancelled = await client.post(
        cancel_url,
        headers=headers(client),
        json=cancellation_payload(cancellation.json()),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert await active_total() == (0, Decimal("0"))
    retried = await upload(client, "approved", path=attempt + "/retry")
    assert retried.status_code == 201, retried.text
    retry_path, retry_plan, _ = await map_uploaded_workbook(client, target, retried)
    chosen = await client.patch(
        retry_path + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": retry_plan.preview_version,
            "decisions": [
                {"movement_id": item["movement_id"], "decision": "insert"}
                for item in await movements(retry_path)
            ],
        },
    )
    assert chosen.status_code == 200, chosen.text
    retry_plan = Preview.model_validate(chosen.json())
    await assert_preview_warnings(retry_path, retry_plan)
    assert (await submit(retry_path, retry_plan)).status_code == 200
    replay = await submit(path, plan)
    assert replay.status_code == 200, replay.text
    assert replay.json()["accepted_result"] == first_result
    assert replay.json()["cancellation_id"] == cancelled.json()["cancellation_id"]
    assert await active_total() == (7, Decimal("4089.75"))


async def test_preview_account_warnings_follow_active_confirmations(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, other = clients
    target = await account(client, "Target")
    alternative = await account(client, "Alternative")
    foreign = await account(other, "Foreign")
    day = "2026-09-01"
    interval = {"start_date": day, "end_date": day}

    async def confirm_balance(owner: httpx.AsyncClient, account_id: str) -> None:
        response = await owner.post(
            f"/api/v1/accounts/{account_id}/balance-confirmations/{day}",
            headers=headers(owner),
            json={"request_id": str(uuid4()), "balance": "0.00", "eod_balance": True},
        )
        assert response.status_code == 201, response.text

    async def confirm_history(owner: httpx.AsyncClient, account_id: str) -> str:
        url = f"/api/v1/accounts/{account_id}/history-confirmations"
        reviewed = await owner.get(url + "/preview", params=interval)
        assert reviewed.status_code == 200, reviewed.text
        response = await owner.post(
            url,
            headers=headers(owner),
            json=interval
            | {
                "request_id": str(uuid4()),
                "observed_facts_digest": reviewed.json()["observed_facts_digest"],
                "history_complete": True,
            },
        )
        assert response.status_code == 201, response.text
        return response.headers["location"]

    def account_warnings(plan: Preview) -> set[tuple[str, str]]:
        assert plan.summary is not None
        return {
            (warning.code, str(warning.account_id))
            for warning in plan.summary.warnings
            if warning.account_id is not None
        }

    await confirm_balance(other, foreign)
    await confirm_history(other, foreign)
    await confirm_history(client, alternative)
    path, plan, mappings = await map_workbook(client, UUID(target))
    missing_balance = "missing_confirmed_balance"
    missing_history = "missing_history_confirmation"
    assert account_warnings(plan) == {
        (missing_balance, target),
        (missing_history, target),
    }

    async def remap(plan: Preview, choices: list[dict[str, str]]) -> Preview:
        updated = await client.put(
            path + "/mappings",
            headers=headers(client),
            json={
                "expected_preview_version": plan.preview_version,
                "mappings": choices,
            },
        )
        assert updated.status_code == 200, updated.text
        return Preview.model_validate(updated.json())

    await confirm_balance(client, target)
    stale = await client.post(
        confirm_url(path), headers=headers(client), json=confirm_payload(plan)
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "stale_preview"
    plan = await remap(plan, mappings)
    assert account_warnings(plan) == {(missing_history, target)}
    confirmed = await confirm_history(client, target)
    plan = await remap(plan, mappings)
    assert account_warnings(plan) == set()

    mixed = [mappings[0] | {"account_id": alternative}, mappings[1]]
    plan = await remap(plan, mixed)
    assert account_warnings(plan) == {(missing_balance, alternative)}
    revoked = await client.post(
        confirmed + "/revoke",
        headers=headers(client),
        json={"request_id": str(uuid4())},
    )
    assert revoked.status_code == 200, revoked.text
    plan = await remap(plan, mixed)
    assert account_warnings(plan) == {
        (missing_balance, alternative),
        (missing_history, target),
    }
    assert await remap(plan, mixed) == plan


async def test_linked_refund_warning_follows_the_original_category(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Refund account"))
    uploaded = await upload(client, "approved")
    assert uploaded.status_code == 201, uploaded.text
    path = uploaded.headers["location"]

    async def refund_movement() -> dict[str, object]:
        rows = (await client.get(path + "/rows")).json()["items"]
        return cast(
            dict[str, object],
            next(
                row["movements"][0]
                for row in rows
                if (row["sheet"], row["row_number"]) == ("Доходы", 4)
            ),
        )

    movement = await refund_movement()
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        category = await connection.scalar(
            text(
                "SELECT id FROM categories WHERE user_id=:id AND kind='expense' LIMIT 1"
            ),
            {"id": owner},
        )
        original = await book(connection, ("-900.00",), owner=owner, account=target)
        refund = await book(
            connection,
            (cast(str, movement["amount"]),),
            owner=owner,
            account=target,
            occurred_on=cast(str, movement["occurred_on"]),
        )
        await classify(
            connection,
            refund,
            refund.facts[0],
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": original.facts[0]},
        )
    _, plan, _ = await map_uploaded_workbook(client, target, uploaded)
    original_url = f"/api/v1/transactions/{original.facts[0]}"
    for category_id in (str(category), None):
        state = (await client.get(original_url)).json()
        changed = await client.patch(
            original_url + "/category",
            headers=headers(client),
            json={
                "expected_revision": state["revision"],
                "request_id": str(uuid4()),
                "category_id": category_id,
            },
        )
        assert changed.status_code == 200, changed.text
        saved = await client.patch(
            path + "/decisions",
            headers=headers(client),
            json={
                "expected_preview_version": plan.preview_version,
                "decisions": [
                    {
                        "movement_id": movement["movement_id"],
                        "decision": "link",
                        "fact_id": str(refund.facts[0]),
                    }
                ],
            },
        )
        assert saved.status_code == 200, saved.text
        plan = Preview.model_validate(saved.json())
        proposal = cast(dict[str, object], (await refund_movement())["proposal"])
        codes = {
            warning["code"]
            for warning in cast(list[dict[str, str]], proposal["warnings"])
        }
        assert ("missing_category" in codes) == (category_id is None)


@pytest.mark.parametrize("paired", [True, False])
async def test_link_warning_uses_existing_transfer_relationship(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    paired: bool,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Transfer source"))
    other_account = UUID(await account(client, "Transfer destination"))
    uploaded = await upload(client, "approved")
    assert uploaded.status_code == 201, uploaded.text
    path = uploaded.headers["location"]
    outgoing = next(
        move
        for row in (await client.get(path + "/rows")).json()["items"]
        for move in row["movements"]
        if move["side"] == "outgoing"
    )
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        debit = await book(
            connection,
            (outgoing["amount"],),
            owner=owner,
            account=target,
            occurred_on=outgoing["occurred_on"],
        )
        counterpart = None
        if paired:
            credit = await book(
                connection, ("1000.00",), owner=owner, account=other_account
            )
            counterpart = credit.facts[0]
        await transfer(connection, debit, debit.facts[0], counterpart)
    _, plan, _ = await map_uploaded_workbook(client, target, uploaded)
    saved = await client.patch(
        path + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": plan.preview_version,
            "decisions": [
                {
                    "movement_id": outgoing["movement_id"],
                    "decision": "link",
                    "fact_id": str(debit.facts[0]),
                }
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["summary"]["warning_row_count"] == 6
    assert (
        "unmatched_transfer"
        in {warning["code"] for warning in saved.json()["summary"]["warnings"]}
    ) == (not paired)
    proposal = next(
        move["proposal"]
        for row in (await client.get(path + "/rows")).json()["items"]
        for move in row["movements"]
        if move["movement_id"] == outgoing["movement_id"]
    )
    codes = {warning["code"] for warning in proposal["warnings"]}
    assert codes == (
        {"transfer_same_account"}
        if paired
        else {"transfer_same_account", "unmatched_transfer"}
    )
    assert (
        await client.post(
            confirm_url(path),
            headers=headers(client),
            json=confirm_payload(Preview.model_validate(saved.json())),
        )
    ).status_code == 200


async def test_import_history_paginates_books_and_isolates_cursors(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = clients
    expected_empty: dict[str, object] = {"items": [], "next_cursor": None}
    assert (await client.get(IMPORTS)).json() == expected_empty
    target = UUID(await account(client, "History"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        first = await book(connection, owner=owner, account=target)
        second = await book(connection, owner=owner, account=target)
    old_attempt_path = f"{IMPORTS}/attempts/{first.attempt}"
    before_retry = await client.get(old_attempt_path)
    assert before_retry.status_code == 200, before_retry.text
    async with financial_engine.begin() as connection:
        cancellation = await cancel(connection, first)
        retry = await book(
            connection, owner=owner, account=target, batch=first.batch, number=2
        )
    async with financial_engine.begin() as connection:
        empty_batch = uuid4()
        await connection.execute(
            text(
                "INSERT INTO import_batches(id,user_id,source_code,format_code,file_sha256,byte_size) "
                "VALUES (:id,:owner,'money_manager','money_manager_xlsx_v1',:sha,42)"
            ),
            {
                "id": empty_batch,
                "owner": owner,
                "sha": sha256(empty_batch.bytes).digest(),
            },
        )
    first_path = f"{IMPORTS}/batches/{first.batch}/attempts"
    second_path = f"{IMPORTS}/batches/{second.batch}/attempts"
    response = await client.get(IMPORTS, params={"limit": 1})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    page = response.json()
    assert page["items"] == [
        {
            "batch_id": str(empty_batch),
            "created_at": page["items"][0]["created_at"],
            "source_code": "money_manager",
            "format_code": "money_manager_xlsx_v1",
            "byte_size": 42,
            "latest_attempt": None,
        }
    ]
    assert page["items"][0]["created_at"].endswith("Z")
    assert (
        await client.get(f"{IMPORTS}/batches/{empty_batch}/attempts")
    ).json() == expected_empty
    workbook_cursor = page["next_cursor"]
    response = await client.get(IMPORTS, params={"cursor": workbook_cursor, "limit": 1})
    assert response.status_code == 200, response.text
    page = response.json()
    assert len(page["items"]) == 1
    response = await client.get(
        IMPORTS, params={"cursor": page["next_cursor"], "limit": 100}
    )
    assert response.status_code == 200, response.text
    last = response.json()
    assert len(last["items"]) == 1
    by_batch = {item["batch_id"]: item for item in page["items"] + last["items"]}
    assert list(by_batch) == [str(key) for key in sorted((first.batch, second.batch))]
    assert page["items"][0]["created_at"] == last["items"][0]["created_at"]
    assert last["next_cursor"] is None

    response = await client.get(first_path, params={"limit": 1})
    assert response.status_code == 200, response.text
    attempts = response.json()
    assert attempts["items"] == [by_batch[str(first.batch)]["latest_attempt"]]
    assert attempts["items"][0]["attempt_id"] == str(retry.attempt)
    attempt_cursor = attempts["next_cursor"]
    response = await client.get(
        first_path, params={"cursor": attempt_cursor, "limit": 100}
    )
    assert response.status_code == 200, response.text
    assert response.json()["next_cursor"] is None
    assert [item["attempt_id"] for item in response.json()["items"]] == [
        str(first.attempt)
    ]
    after_retry = await client.get(old_attempt_path)
    assert after_retry.status_code == 200, after_retry.text
    assert after_retry.json() == before_retry.json() | {
        "cancellation_id": str(cancellation)
    }
    assert (await other.get(IMPORTS)).json() == expected_empty
    for path, key in (
        (first_path, first.batch),
        (old_attempt_path, first.attempt),
        (f"{old_attempt_path}/cancellation", first.attempt),
    ):
        denied = await other.get(path)
        missing = await other.get(path.replace(str(key), str(uuid4())))
        assert denied.status_code == 404
        assert missing.status_code == 404
        assert denied.headers["cache-control"] == "no-store"
        assert denied.json() == missing.json()
    for response in (
        await other.get(IMPORTS, params={"cursor": workbook_cursor}),
        await client.get(IMPORTS, params={"cursor": attempt_cursor}),
        await client.get(IMPORTS, params={"cursor": ""}),
        await client.get(first_path, params={"cursor": workbook_cursor}),
        await client.get(second_path, params={"cursor": attempt_cursor}),
    ):
        assert response.status_code == 422
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["error"]["code"] == "invalid_cursor"
        assert response.json()["error"]["fields"] == [
            {"location": "query", "path": ["cursor"], "code": "invalid_cursor"}
        ]
    for limit in (0, 101):
        assert (await client.get(IMPORTS, params={"limit": limit})).json()["error"][
            "code"
        ] == "validation_error"


async def test_import_history_reports_effective_status_and_keeps_cleared_attempts(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = clients
    for name in ("approved", "missing_sheet"):
        uploaded = await upload(client, name)
        assert uploaded.status_code == 201, uploaded.text
        staged = uploaded.json()
        result = await client.get(f"{IMPORTS}/attempts/{staged['attempt_id']}")
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["status"] == staged["status"]
        assert data["accepted_result"] is None
        assert "preview_digest" not in data
        assert "summary" not in data
        if name == "missing_sheet":
            assert data["status"] == "rejected"
            assert data["error_code"] == staged["issue"]["code"]

    target = UUID(await account(client, "Cleared history"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        old = await book(connection, owner=owner, account=target, accept=False)
    processing = uuid4()
    path = f"{IMPORTS}/attempts/{old.attempt}"
    before = await client.get(path)
    assert before.status_code == 200, before.text
    assert before.json()["status"] == "expired"
    assert before.json()["source_row_count"] is None
    async with financial_engine.begin() as connection:
        await connection.execute(
            text("UPDATE import_attempts SET status='expired' WHERE id=:id"),
            {"id": old.attempt},
        )
        for table in ("import_movements", "import_rows", "import_account_mappings"):
            await connection.execute(
                text(f"DELETE FROM {table} WHERE attempt_id=:id"), {"id": old.attempt}
            )
        await connection.execute(
            text(
                "UPDATE import_attempts SET content_present=false,content_purged_at=now() WHERE id=:id"
            ),
            {"id": old.attempt},
        )
        await connection.execute(
            text(
                "INSERT INTO import_attempts(id,user_id,batch_id,attempt_number,received_at,expires_at,parser_version) "
                "VALUES (:id,:owner,:batch,2,now(),now()+interval '24 hours','synthetic_v1')"
            ),
            {"id": processing, "owner": owner, "batch": old.batch},
        )
    assert (await client.get(path)).json() == before.json()
    path = f"{IMPORTS}/attempts/{processing}"
    assert (await client.get(path)).json()["status"] == "processing"
    async with financial_engine.begin() as connection:
        await connection.execute(
            text("UPDATE import_attempts SET status='abandoned' WHERE id=:id"),
            {"id": processing},
        )
    assert (await client.get(path)).json()["status"] == "abandoned"


async def test_import_history_reads_saved_confirm_and_cancellations(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Saved results"))
    path, published, _ = await map_workbook(client, target)
    response = await client.post(
        confirm_url(path), json=confirm_payload(published), headers=headers(client)
    )
    assert response.status_code == 200, response.text
    saved = response.json()["accepted_result"]
    path = path.removesuffix("/preview")
    response = await client.get(path)
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["accepted_result"] == saved
    assert detail["status"] == "accepted"
    assert detail["accepted_at"].endswith("Z")
    assert detail["cancellation_id"] is None
    assert (await client.get(f"{path}/cancellation")).status_code == 404

    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        credit = await book(connection, ("100.00",), owner=owner)
        all_links = await linked_book(connection, credit)
        mixed = await book(
            connection,
            ("-110.00", "100.00"),
            account=target,
            owner=owner,
            transfer_row=True,
            linked_incoming=credit,
        )
    async with financial_engine.begin() as connection:
        identifiers = (
            await cancel(connection, all_links),
            await cancel(connection, mixed),
        )
        await archive_account(connection, mixed)
    for value, identity, excluded in (
        (all_links, identifiers[0], []),
        (mixed, identifiers[1], [str(mixed.facts[0])]),
    ):
        path = f"{IMPORTS}/attempts/{value.attempt}"
        response = await client.get(path)
        assert response.status_code == 200, response.text
        accepted = response.json()
        assert accepted["status"] == "accepted"
        assert accepted["cancellation_id"] == str(identity)
        assert (
            accepted["accepted_result"]
            == (await client.get(f"{path}/preview")).json()["accepted_result"]
        )
        response = await client.get(f"{path}/cancellation")
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        cancelled = response.json()
        assert cancelled["status"] == "cancelled"
        assert cancelled["attempt_id"] == str(value.attempt)
        assert cancelled["batch_id"] == str(value.batch)
        assert cancelled["cancellation_id"] == str(identity)
        assert cancelled["reason"] == "Synthetic correction"
        assert cancelled["cancelled_at"].endswith("Z")
        assert cancelled["result"]["excluded_ids"] == excluded
        assert cancelled["result"]["preserved_link_ids"] == [str(credit.facts[0])]
        assert "accepted_plan" not in cancelled


def cancellation_payload(plan: dict[str, object]) -> dict[str, object]:
    return {
        "plan_version": plan["plan_version"],
        "preview_digest": plan["preview_digest"],
        "confirm_cancellation": True,
        "reason": "  Synthetic correction  ",
    }


async def test_reimport_correction_keeps_old_commands_bound_to_their_attempt(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, other = clients
    account_a = UUID(await account(client, "Original mapping"))
    account_b = UUID(await account(client, "Corrected mapping"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": account_a}
        )
        source = await book(connection, owner=owner, account=account_a, accept=False)
        target = replace(source, account=account_b)
        history_a = await confirmation(connection, source, end="2026-12-01")
        history_b = await confirmation(connection, target, end="2026-12-01")

    path, reviewed, old_mappings = await map_workbook(client, account_a)
    attempt_url = path.removesuffix("/preview")
    retry_url = attempt_url + "/retry"
    cancel_url = attempt_url + "/cancellation"
    rows = (await client.get(path + "/rows")).json()["items"]
    movement = next(row["movements"][0] for row in rows if row["sheet"] == "Расходы")
    decision = await client.patch(
        path + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": reviewed.preview_version,
            "financial_decisions": [
                {
                    "movement_id": movement["movement_id"],
                    "selection": {"kind": "transfer", "own_accounts": True},
                },
            ],
        },
    )
    assert decision.status_code == 200, decision.text
    reviewed = Preview.model_validate(decision.json())
    old_confirm = confirm_payload(reviewed)
    accepted = await client.post(
        confirm_url(path), headers=headers(client), json=old_confirm
    )
    assert accepted.status_code == 200, accepted.text
    original = accepted.json()
    assert len(original["accepted_result"]["transfer_links"]) == 1
    original_fact = original["accepted_result"]["movements"][0]["transaction_id"]
    transaction_url = f"/api/v1/transactions/{original_fact}"
    assert (
        await client.post("/api/v1/transactions", headers=headers(client), json={})
    ).status_code == 405
    assert (
        await client.patch(
            transaction_url, headers=headers(client), json={"amount": "1.00"}
        )
    ).status_code == 405
    assert (
        await client.delete(transaction_url, headers=headers(client))
    ).status_code == 405
    refused = await upload(client, "approved", path=retry_url)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "preview_unavailable"

    old_cancel = cancellation_payload(
        (await client.get(cancel_url + "/preview")).json()
    )
    cancelled = await client.post(cancel_url, headers=headers(client), json=old_cancel)
    assert cancelled.status_code == 200, cancelled.text
    old_result = original | {"cancellation_id": cancelled.json()["cancellation_id"]}
    assert (await client.get(transaction_url)).status_code == 404
    assert (await upload(client, "approved")).json() == old_result
    mismatch = await upload(client, "styled_empty_cell", path=retry_url)
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "import_file_mismatch"
    forbidden = await upload(other, "approved", path=retry_url)
    missing = await upload(
        other, "approved", path=f"{IMPORTS}/attempts/{uuid4()}/retry"
    )
    assert forbidden.status_code == missing.status_code == 404
    assert forbidden.json() == missing.json()

    retried = await upload(client, "approved", path=retry_url)
    assert retried.status_code == 201, retried.text
    fresh = Preview.model_validate(retried.json())
    assert fresh.batch_id == reviewed.batch_id
    assert fresh.attempt_id != reviewed.attempt_id
    assert fresh.expires_at > reviewed.expires_at
    new_path = retried.headers["location"]
    mappings = (await client.get(new_path + "/mappings")).json()["items"]
    assert len(mappings) == len(old_mappings)
    assert all(item["account_id"] is None for item in mappings)
    assert {item["mapping_id"] for item in mappings}.isdisjoint(
        item["mapping_id"] for item in old_mappings
    )
    assert (await upload(client, "approved")).json() == old_result

    _, mapped, _ = await map_uploaded_workbook(client, account_b, retried)
    new_confirm = confirm_payload(mapped)
    new_cancel_url = new_path.removesuffix("/preview") + "/cancellation"
    assert new_confirm["preview_digest"] != old_confirm["preview_digest"]
    for url, payload, expected in (
        (confirm_url(path), old_confirm, old_result),
        (cancel_url, old_cancel, cancelled.json()),
    ):
        assert (
            await client.post(url, headers=headers(client), json=payload)
        ).json() == expected
    stale = await client.post(
        confirm_url(new_path),
        headers=headers(client),
        json=new_confirm | {"preview_digest": old_confirm["preview_digest"]},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale_preview"
    assert (await client.get(new_path)).json() == mapped.model_dump(mode="json")

    async def fail_final_write(
        session: AsyncSession, user_id: UUID, attempt_id: UUID, action_id: UUID
    ) -> AttemptView:
        result = await accept_attempt(session, user_id, attempt_id, action_id)
        await session.execute(text("SELECT 1 / 0"))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(confirmation_service, "accept_attempt", fail_final_write)
        failed = await client.post(
            confirm_url(new_path), headers=headers(client), json=new_confirm
        )
    assert failed.status_code == 500, failed.text
    assert (await client.get(new_path)).json() == mapped.model_dump(mode="json")
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM transactions WHERE cancelled_by_id IS NULL")
            )
            == 0
        )
    history_a_url = f"/api/v1/accounts/{account_a}/history-confirmations/{history_a}"
    history_b_url = f"/api/v1/accounts/{account_b}/history-confirmations/{history_b}"
    coverage_a = (await client.get(history_a_url)).json()
    assert coverage_a["revocation_reason"] == "facts_added"
    assert (await client.get(history_b_url)).json()["revocation_reason"] is None

    accepted = await client.post(
        confirm_url(new_path), headers=headers(client), json=new_confirm
    )
    assert accepted.status_code == 200, accepted.text
    new_result = accepted.json()
    assert new_result["accepted_result"]["transfer_links"] == []
    stale = await client.post(new_cancel_url, headers=headers(client), json=old_cancel)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale_preview"
    for url, payload, expected in (
        (confirm_url(path), old_confirm, old_result),
        (cancel_url, old_cancel, cancelled.json()),
    ):
        assert (
            await client.post(url, headers=headers(client), json=payload)
        ).json() == expected
    again = await upload(client, "approved", path=retry_url)
    assert again.status_code == 200, again.text
    assert again.headers["location"] == new_path
    assert again.json() == new_result == (await upload(client, "approved")).json()
    assert (await client.get(history_a_url)).json() == coverage_a
    assert (await client.get(history_b_url)).json()[
        "revocation_reason"
    ] == "facts_added"

    async with financial_engine.begin() as connection:
        expired = await book(connection, owner=owner, account=account_b, accept=False)
    app = create_app()
    app.state.import_storage = WorkbookStorage(tmp_path / "restart")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 12345)),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
            cookies=client.cookies,
        ) as restarted,
    ):
        async with asyncio.timeout(5):
            await app.state.import_cleanup_ready.wait()
        assert (await restarted.get(path)).json() == old_result
        assert (await restarted.get(cancel_url)).json() == cancelled.json()
        replay = await upload(restarted, "approved", path=retry_url)
        assert replay.status_code == 200 and replay.json() == new_result
        stale = await restarted.post(
            new_cancel_url, headers=headers(restarted), json=old_cancel
        )
        assert stale.status_code == 409
    old_ids = set(cancelled.json()["result"]["excluded_ids"])
    new_ids = {
        item["transaction_id"] for item in new_result["accepted_result"]["movements"]
    }
    assert old_ids.isdisjoint(new_ids)
    async with financial_engine.connect() as connection:
        facts = (
            (
                await connection.execute(
                    text("SELECT id, account_id, cancelled_by_id FROM transactions")
                )
            )
            .tuples()
            .all()
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT content_purged_at IS NOT NULL FROM import_attempts WHERE id=:id"
                ),
                {"id": expired.attempt},
            )
            is True
        )
    assert {
        str(identity)
        for identity, account_id, marker in facts
        if account_id == account_a and marker
    } == old_ids
    assert {
        str(identity)
        for identity, account_id, marker in facts
        if account_id == account_b and marker is None
    } == new_ids


@pytest.mark.parametrize("mode", ["insert", "mixed", "link"])
async def test_cancel_book_through_api(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    mode: str,
) -> None:
    client, other = clients
    target = UUID(await account(client, "Cancellation target"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        credit = await book(connection, ("100.00",), owner=owner, account=target)
        if mode == "link":
            value = await linked_book(connection, credit)
            excluded, preserved = [], [credit.facts[0]]
        elif mode == "mixed":
            value = await book(
                connection,
                ("-110.00", "100.00"),
                owner=owner,
                transfer_row=True,
                linked_incoming=credit,
            )
            excluded, preserved = [value.facts[0]], [credit.facts[0]]
        else:
            value = await book(connection, owner=owner, account=target)
            excluded, preserved = [value.facts[0]], []
        coverage = {
            await confirmation(connection, value),
            await confirmation(connection, value, start="2026-09-30"),
        }
        outside = await confirmation(
            connection, value, start="2026-10-02", end="2026-10-02"
        )
        anchor = await confirmation(connection, value, balance=True, start="2026-09-30")
    async with financial_engine.begin() as connection:
        await archive_account(connection, value)

    attempt = f"{IMPORTS}/attempts/{value.attempt}"
    url = attempt + "/cancellation"
    balance_url = f"/api/v1/accounts/{value.account}/balance/2026-10-01"
    assert (await client.get(balance_url)).json()["status"] == "estimated"
    accepted = (await client.get(attempt)).json()["accepted_result"]
    response = await client.get(url + "/preview")
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan["can_cancel"] is True
    assert [item["transaction_id"] for item in plan["excluded"]] == list(
        map(str, excluded)
    )
    assert [item["transaction_id"] for item in plan["preserved_links"]] == list(
        map(str, preserved)
    )
    assert {
        UUID(item["confirmation_id"]) for item in plan["history_confirmations"]
    } == (coverage if excluded else set())
    payload = cancellation_payload(plan)
    assert (await other.get(url + "/preview")).status_code == 404
    assert (
        await other.post(url, json=payload, headers=headers(other))
    ).status_code == 404
    assert (await client.post(url, json=payload)).status_code == 403
    assert (
        await client.post(url, json=payload | {"reason": " "}, headers=headers(client))
    ).status_code == 422

    response = await client.post(url, json=payload, headers=headers(client))
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["reason"] == "Synthetic correction"
    assert saved["result"]["excluded_ids"] == list(map(str, excluded))
    assert saved["result"]["preserved_link_ids"] == list(map(str, preserved))
    assert (await client.get(url)).json() == saved
    current_balance = (await client.get(balance_url)).json()
    assert current_balance["anchor"]["confirmation_id"] == str(anchor)
    assert current_balance["reason"] == ("incomplete_history" if excluded else None)
    for identity in coverage:
        interval = await client.get(
            f"/api/v1/accounts/{value.account}/history-confirmations/{identity}"
        )
        assert interval.json()["revocation_reason"] == (
            "facts_removed" if excluded else None
        )
    assert (await client.get(attempt)).json()["accepted_result"] == accepted
    assert (
        await client.post(
            url,
            json=payload | {"reason": "A different reason"},
            headers=headers(client),
        )
    ).json() == saved
    conflict = await client.post(
        url, json=payload | {"preview_digest": "0" * 64}, headers=headers(client)
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "cancellation_plan_conflict"
    async with financial_engine.connect() as connection:
        revoked = set(
            await connection.scalars(
                text(
                    "SELECT id FROM history_confirmations WHERE revocation_action_id IS NOT NULL"
                )
            )
        )
        assert revoked == (coverage if excluded else set())
        assert (
            await connection.scalar(
                text(
                    "SELECT revocation_action_id FROM balance_confirmations WHERE id=:id"
                ),
                {"id": anchor},
            )
            is None
        )
        assert outside not in revoked
        assert set(
            await connection.scalars(
                text("SELECT id FROM transactions WHERE cancelled_by_id IS NOT NULL")
            )
        ) == set(excluded)


@pytest.mark.parametrize(
    "dependency", ["link", "refund_in", "refund_out", "transfer", "confirm_transfer"]
)
async def test_cancellation_preview_identifies_live_dependencies(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    dependency: str,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Dependency target"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        value = await book(connection, owner=owner, account=target)

    url = f"{IMPORTS}/attempts/{value.attempt}/cancellation"
    before = (await client.get(url + "/preview")).json()
    assert before["can_cancel"]
    async with financial_engine.begin() as connection:
        if dependency == "link":
            dependent = await linked_book(connection, value)
        else:
            other = await book(connection, ("100.00",), owner=owner)
            if dependency == "confirm_transfer":
                dependent = await linked_book(
                    connection, value, transfer_pair=(value.facts[0], other.facts[0])
                )
            elif dependency == "transfer":
                link_id = await transfer(
                    connection, value, value.facts[0], other.facts[0]
                )
            else:
                refund, original = (
                    (other, value) if dependency == "refund_in" else (value, other)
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

    if dependency == "confirm_transfer":
        url = f"{IMPORTS}/attempts/{dependent.attempt}/cancellation"
    else:
        stale = await client.post(
            url, json=cancellation_payload(before), headers=headers(client)
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["error"]["code"] == "stale_preview"
    blocked = (await client.get(url + "/preview")).json()
    assert blocked["can_cancel"] is False
    if dependency == "link":
        assert blocked["blocking_observations"] == [
            {
                "batch_id": str(dependent.batch),
                "attempt_id": str(dependent.attempt),
                "transaction_id": str(value.facts[0]),
            }
        ]
    else:
        (relationship,) = blocked["blocking_relationships"]
        assert relationship["kind"] == (
            "refund" if dependency.startswith("refund") else "transfer"
        )
        assert str(value.facts[0]) in (
            relationship["from_transaction_id"],
            relationship["to_transaction_id"],
        )
        if dependency == "transfer":
            assert relationship["id"] == str(link_id)
        if dependency == "confirm_transfer":
            assert blocked["excluded"] == []
    denied = await client.post(
        url, json=cancellation_payload(blocked), headers=headers(client)
    )
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "cancellation_blocked"
    assert (await client.get(url)).status_code == 404
    if dependency == "confirm_transfer":
        transaction_url = f"/api/v1/transactions/{value.facts[0]}"
        transfer_url = transaction_url + "/transfer-change"
        unlink = {"operation": "unlink"}
        planned = await client.post(
            transfer_url + "/preview", headers=headers(client), json=unlink
        )
        assert planned.status_code == 200, planned.text
        ended = await client.post(
            transfer_url,
            headers=headers(client),
            json=unlink
            | {
                "request_id": str(uuid4()),
                "preview_digest": planned.json()["preview_digest"],
            },
        )
        assert ended.status_code == 200, ended.text
        ready = (await client.get(url + "/preview")).json()
        assert ready["can_cancel"] is True
        cancelled = await client.post(
            url, json=cancellation_payload(ready), headers=headers(client)
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["result"]["excluded_ids"] == []
        assert (await client.get(transaction_url)).json()["kind"] == "unclassified"
        assert (await client.get(f"/api/v1/transactions/{other.facts[0]}")).json()[
            "kind"
        ] == "unclassified"
    if dependency == "link":
        dependent_url = f"{IMPORTS}/attempts/{dependent.attempt}/cancellation"
        dependent_plan = (await client.get(dependent_url + "/preview")).json()
        response = await client.post(
            dependent_url,
            json=cancellation_payload(dependent_plan),
            headers=headers(client),
        )
        assert response.status_code == 200, response.text
        ready = (await client.get(url + "/preview")).json()
        assert ready["can_cancel"] is True
        assert ready["blocking_observations"] == []
        assert (
            await client.post(
                url, json=cancellation_payload(ready), headers=headers(client)
            )
        ).status_code == 200


@pytest.mark.parametrize("relationship", ["transfer", "refund"])
async def test_cancellation_preserves_history_of_internal_relationships(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    relationship: str,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Internal relationship"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        value = await book(
            connection,
            ("-100.00", "100.00"),
            owner=owner,
            account=target,
            transfer_row=relationship == "transfer",
        )
        outgoing, incoming = value.facts
        if relationship == "transfer":
            link_id = await transfer(connection, value, outgoing, incoming)
        else:
            await classify(
                connection,
                value,
                incoming,
                kind="link_refund",
                changes={
                    "kind": "refund",
                    "refund_of_transaction_id": outgoing,
                },
            )
    url = f"{IMPORTS}/attempts/{value.attempt}/cancellation"
    plan = (await client.get(url + "/preview")).json()
    assert plan["can_cancel"] is True
    (internal,) = plan["internal_relationships"]
    assert internal["kind"] == relationship
    response = await client.post(
        url, json=cancellation_payload(plan), headers=headers(client)
    )
    assert response.status_code == 200, response.text
    cancelled_id = UUID(response.json()["cancellation_id"])
    async with financial_engine.connect() as connection:
        if relationship == "transfer":
            assert (
                await connection.scalar(
                    text("SELECT cancelled_by_id FROM transfer_links WHERE id=:id"),
                    {"id": link_id},
                )
                == cancelled_id
            )
        else:
            assert (
                await connection.scalar(
                    text(
                        "SELECT refund_of_transaction_id FROM transactions WHERE id=:id"
                    ),
                    {"id": incoming},
                )
                == outgoing
            )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM transactions WHERE cancelled_by_id=:id"),
                {"id": cancelled_id},
            )
            == 2
        )
    for identity in (outgoing, incoming):
        assert (await client.get(f"/api/v1/transactions/{identity}")).status_code == 404


async def test_cancellation_rolls_back_at_commit_then_replays_after_lost_response(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Atomic cancellation"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        value = await book(
            connection, ("-100.00", "100.00"), owner=owner, account=target
        )
        history_id = await confirmation(connection, value)
    url = f"{IMPORTS}/attempts/{value.attempt}/cancellation"
    plan = (await client.get(url + "/preview")).json()
    payload = cancellation_payload(plan)

    async def incomplete_exclusion(
        session: AsyncSession,
        *,
        user_id: UUID,
        action_id: UUID,
        cancellation_id: UUID,
        transaction_ids: set[UUID],
        transfer_link_ids: set[UUID],
    ) -> None:
        await exclude_imported_facts(
            session,
            user_id=user_id,
            action_id=action_id,
            cancellation_id=cancellation_id,
            transaction_ids={min(transaction_ids)},
            transfer_link_ids=transfer_link_ids,
        )

    with monkeypatch.context() as patch:
        patch.setattr(
            cancellation_service, "exclude_imported_facts", incomplete_exclusion
        )
        response = await client.post(url, json=payload, headers=headers(client))
    assert response.status_code == 500, response.text
    assert (await client.get(url)).status_code == 404
    assert (await client.get(url + "/preview")).json() == plan
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_actions WHERE action_type='import_cancel'"
                )
            )
            == 0
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT revocation_action_id FROM history_confirmations WHERE id=:id"
                ),
                {"id": history_id},
            )
            is None
        )
        assert (
            await connection.scalar(
                text("SELECT facts_version FROM accounts WHERE id=:id"), {"id": target}
            )
            == 2
        )

    lost = False

    async def lose_response(response: httpx.Response) -> None:
        nonlocal lost
        assert response.status_code == 200, response.text
        if not lost:
            lost = True
            raise httpx.ReadError(
                "Cancellation response was lost", request=response.request
            )

    client.event_hooks["response"].append(lose_response)
    try:
        replies = await asyncio.gather(
            client.post(url, json=payload, headers=headers(client)),
            client.post(url, json=payload, headers=headers(client)),
            return_exceptions=True,
        )
    finally:
        client.event_hooks["response"].remove(lose_response)
    saved = (await client.get(url)).json()
    (failure,) = [reply for reply in replies if isinstance(reply, BaseException)]
    (success,) = [reply for reply in replies if isinstance(reply, httpx.Response)]
    assert isinstance(failure, httpx.ReadError)
    assert success.json() == saved
    assert (
        await client.post(url, json=payload, headers=headers(client))
    ).json() == saved
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT count(*) FROM import_cancellations"))
            == 1
        )
        assert (
            await connection.scalar(
                text("SELECT facts_version FROM accounts WHERE id=:id"), {"id": target}
            )
            == 4
        )


@pytest.mark.parametrize("first", ["cancellation", "dependency"])
@pytest.mark.parametrize("competing", ["link", "transfer", "refund", "confirmation"])
async def test_cancellation_serializes_with_financial_writers(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    competing: str,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Concurrent cancellation"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        value = await book(connection, owner=owner, account=target)
        other = await book(connection, ("100.00",), owner=owner)
    url = f"{IMPORTS}/attempts/{value.attempt}/cancellation"
    plan = (await client.get(url + "/preview")).json()

    async def cancel_request() -> httpx.Response:
        return await client.post(
            url, json=cancellation_payload(plan), headers=headers(client)
        )

    async def write_dependency(connection: AsyncConnection) -> None:
        if competing == "link":
            await linked_book(connection, value)
        elif competing == "transfer":
            await transfer(connection, value, value.facts[0], other.facts[0])
        elif competing == "refund":
            await classify(
                connection,
                other,
                other.facts[0],
                kind="link_refund",
                changes={
                    "kind": "refund",
                    "refund_of_transaction_id": value.facts[0],
                },
            )
        else:
            await confirmation(connection, value)

    if first == "dependency":
        async with financial_engine.begin() as connection:
            await write_dependency(connection)
            request = asyncio.create_task(cancel_request())
            await wait_for_confirm_lock(connection, request)
        response = await request
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "stale_preview"
        assert (await client.get(url)).status_code == 404
        return

    holder: asyncio.Future[AsyncConnection] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def pause_before_excluding(
        session: AsyncSession,
        *,
        user_id: UUID,
        action_id: UUID,
        cancellation_id: UUID,
        transaction_ids: set[UUID],
        transfer_link_ids: set[UUID],
    ) -> None:
        holder.set_result(await session.connection())
        await release.wait()
        await exclude_imported_facts(
            session,
            user_id=user_id,
            action_id=action_id,
            cancellation_id=cancellation_id,
            transaction_ids=transaction_ids,
            transfer_link_ids=transfer_link_ids,
        )

    monkeypatch.setattr(
        cancellation_service, "exclude_imported_facts", pause_before_excluding
    )

    history_url = f"/api/v1/accounts/{target}/history-confirmations"
    interval = {"start_date": "2026-10-01", "end_date": "2026-10-01"}
    reviewed = (await client.get(history_url + "/preview", params=interval)).json()

    async def rejected_dependency() -> None:
        if competing == "confirmation":
            rejected = await client.post(
                history_url,
                headers=headers(client),
                json={
                    **interval,
                    "request_id": str(uuid4()),
                    "history_complete": True,
                    "observed_facts_digest": reviewed["observed_facts_digest"],
                },
            )
            assert rejected.status_code == 409, rejected.text
            return
        with pytest.raises(DBAPIError) as caught:
            async with financial_engine.begin() as connection:
                await write_dependency(connection)
        assert getattr(caught.value.orig, "sqlstate", None) == "23514"

    async with asyncio.TaskGroup() as tasks:
        request = tasks.create_task(cancel_request())
        async with asyncio.timeout(5):
            connection = await holder
        writer = tasks.create_task(rejected_dependency())
        try:
            await wait_for_confirm_lock(connection, writer)
            repeated = tasks.create_task(cancel_request())
        finally:
            release.set()
    response = request.result()
    assert response.status_code == 200, response.text
    assert repeated.result().json() == response.json()
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT count(*) FROM import_cancellations"))
            == 1
        )
        assert (
            await connection.scalar(text("SELECT count(*) FROM history_confirmations"))
            == 0
        )


async def test_confirm_replays_saved_result_after_response_is_lost(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, other = clients
    target = UUID(await account(client, "Confirm target"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        fixture = await book(connection, owner=owner, account=target, accept=False)
        history = await confirmation(
            connection, fixture, start="2026-09-01", end="2026-12-01"
        )
    path, published, _ = await map_workbook(client, target)
    assert published.summary is not None
    url = confirm_url(path)
    payload = confirm_payload(published)

    async def lose_response(response: httpx.Response) -> None:
        assert response.status_code == 200, response.text
        raise httpx.ReadError("Confirm response was lost", request=response.request)

    client.event_hooks["response"].append(lose_response)
    try:
        with pytest.raises(httpx.ReadError, match="Confirm response was lost"):
            await client.post(url, json=payload, headers=headers(client))
    finally:
        client.event_hooks["response"].remove(lose_response)

    result = (await client.get(path)).json()
    assert result["status"] == "accepted"
    assert (
        result["accepted_result"]["inserted_count"] == published.summary.movement_count
    )
    assert result["accepted_result"]["linked_count"] == 0
    replay = await client.post(url, json=payload, headers=headers(client))
    assert replay.status_code == 200, replay.text
    assert replay.json() == result
    reupload = await upload(client, "approved")
    assert reupload.status_code == 200, reupload.text
    assert reupload.headers["location"] == path
    assert reupload.json() == result

    stale = await client.post(
        url, json=payload | {"preview_digest": "0" * 64}, headers=headers(client)
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"] == {
        "code": "stale_preview",
        "message": "Импорт уже подтверждён. Откройте сохранённый результат импорта.",
    }
    without_consent = await client.post(
        url, json=payload | {"confirm_source": False}, headers=headers(client)
    )
    assert without_consent.status_code == 409, without_consent.text
    assert without_consent.json()["error"]["code"] == "preview_unavailable"
    forbidden = await other.post(url, json=payload, headers=headers(other))
    missing = await other.post(
        f"{IMPORTS}/attempts/{uuid4()}/confirm", json=payload, headers=headers(other)
    )
    assert forbidden.status_code == missing.status_code == 404
    assert forbidden.json() == missing.json()
    assert (await client.post(url, json=payload)).status_code == 403

    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT count(*) FROM transactions"))
            == published.summary.movement_count
        )
        assert not await connection.scalar(
            text("SELECT count(*) FROM import_rows WHERE raw_payload IS NOT NULL")
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_actions WHERE action_type='import_confirm'"
                )
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("SELECT facts_version FROM accounts WHERE id=:id"), {"id": target}
            )
            == published.summary.movement_count
        )
        revoked = await connection.scalar(
            text("SELECT revocation_action_id FROM history_confirmations WHERE id=:id"),
            {"id": history},
        )
        assert revoked is not None
        assert revoked == await connection.scalar(
            text("SELECT accepted_action_id FROM import_attempts WHERE id=:id"),
            {"id": published.attempt_id},
        )


@pytest.mark.parametrize("valid_digest", [True, False])
async def test_confirm_reads_saved_result_only_for_a_matching_digest(
    financial_engine: AsyncEngine,
    valid_digest: bool,
) -> None:
    async with financial_engine.begin() as connection:
        prior = await book(connection)
        digest = await connection.scalar(
            text("SELECT preview_digest FROM import_attempts WHERE id=:id"),
            {"id": prior.attempt},
        )
    assert isinstance(digest, bytes)
    result_reads = 0

    def count_result_reads(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        nonlocal result_reads
        if "financial_actions.details" in statement:
            result_reads += 1

    request = ConfirmImportRequest(
        expected_preview_version=1,
        preview_digest=digest.hex() if valid_digest else "0" * 64,
        confirm_source=True,
    )
    event.listen(
        financial_engine.sync_engine, "before_cursor_execute", count_result_reads
    )
    try:
        async with create_session_factory(financial_engine)() as session:
            if valid_digest:
                result = await confirmation_service.confirm_import(
                    session, prior.owner, prior.attempt, request
                )
                assert result.accepted_result is not None
            else:
                with pytest.raises(PreviewConflict, match="stale_preview"):
                    await confirmation_service.confirm_import(
                        session, prior.owner, prior.attempt, request
                    )
    finally:
        event.remove(
            financial_engine.sync_engine, "before_cursor_execute", count_result_reads
        )
    assert result_reads == int(valid_digest)


async def test_confirm_replays_expired_history_after_archive_and_cancellation(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Historical import"))
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        prior = await book(connection, owner=owner, account=target)
        version, digest = (
            await connection.execute(
                text(
                    "SELECT preview_version, preview_digest FROM import_attempts WHERE id=:id"
                ),
                {"id": prior.attempt},
            )
        ).one()

    path = f"{IMPORTS}/attempts/{prior.attempt}/preview"
    accepted = Preview.model_validate((await client.get(path)).json())
    assert accepted.expires_at < datetime.now(UTC)
    assert accepted.accepted_result is not None
    async with financial_engine.begin() as connection:
        await classify(connection, prior, prior.facts[0])
        await archive_account(connection, prior)
    account_url = f"/api/v1/accounts/{target}"
    balance = (await client.get(account_url + "/balance/2026-10-01")).json()
    assert balance["status"] == "unknown" and balance["reason"] == "no_anchor"
    assert (
        await client.delete(account_url, headers=headers(client))
    ).status_code == 405
    payload = {
        "expected_preview_version": version + 1,
        "preview_digest": digest.hex(),
        "confirm_source": True,
    }
    replay = await client.post(confirm_url(path), json=payload, headers=headers(client))
    assert replay.status_code == 200, replay.text
    assert Preview.model_validate(replay.json()) == accepted

    async with financial_engine.begin() as connection:
        cancellation = await cancel(connection, prior)
    replay = await client.post(confirm_url(path), json=payload, headers=headers(client))
    assert replay.status_code == 200, replay.text
    assert Preview.model_validate(replay.json()) == accepted.model_copy(
        update={"cancellation_id": cancellation}
    )
    restored = await client.post(
        account_url + "/restore",
        json={"request_id": str(uuid4())},
        headers=headers(client),
    )
    assert restored.status_code == 200, restored.text
    after_restore = await client.post(
        confirm_url(path), json=payload, headers=headers(client)
    )
    assert after_restore.status_code == 200 and after_restore.json() == replay.json()
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(
                text("SELECT cancelled_by_id FROM transactions WHERE id=:id"),
                {"id": prior.facts[0]},
            )
            == cancellation
        )


@pytest.mark.parametrize("link_purchase", [False, True])
async def test_confirm_posts_reviewed_categories_transfer_and_refund(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    link_purchase: bool,
) -> None:
    client, _ = clients
    main = await account(client, "Main")
    savings = await account(client, "Savings")
    category_response = await client.post(
        "/api/v1/categories",
        json={"kind": "expense", "name": "Synthetic category"},
        headers=headers(client),
    )
    assert category_response.status_code == 201, category_response.text
    category_id = category_response.json()["id"]
    upload_response = await upload(client, "approved")
    assert upload_response.status_code == 201
    path = upload_response.headers["location"]
    rows = (await client.get(f"{path}/rows")).json()["items"]
    by_row = {(row["sheet"], row["row_number"]): row["movements"] for row in rows}
    fee = by_row["Расходы", 5][0]
    fee_comment = next(
        row["source_values"]["comment"] for row in rows if row["movements"][0] == fee
    )
    rule = await client.post(
        "/api/v1/categorization-rules",
        headers=headers(client),
        json={
            "category_id": category_id,
            "pattern": fee_comment,
            "priority": 1,
        },
    )
    assert rule.status_code == 201, rule.text
    purchase = by_row["Расходы", 3][0]
    groceries = by_row["Расходы", 4][0]
    refund = by_row["Доходы", 4][0]
    sides = {move["side"]: move for move in by_row["Переводы", 3]}
    match_decisions = {}
    if link_purchase:
        async with financial_engine.begin() as connection:
            owner = await connection.scalar(
                text("SELECT user_id FROM accounts WHERE id=:id"), {"id": UUID(main)}
            )
            original = await book(
                connection,
                (purchase["amount"],),
                owner=owner,
                account=UUID(main),
                occurred_on=purchase["occurred_on"],
            )
            outgoing = sides["outgoing"]
            prior_transfer_side = await book(
                connection,
                (outgoing["amount"],),
                owner=owner,
                account=UUID(main),
                occurred_on=outgoing["occurred_on"],
            )
        match_decisions = {
            "decisions": [
                {
                    "movement_id": purchase["movement_id"],
                    "decision": "link",
                    "fact_id": str(original.facts[0]),
                },
                {
                    "movement_id": outgoing["movement_id"],
                    "decision": "link",
                    "fact_id": str(prior_transfer_side.facts[0]),
                },
            ]
        }
    mappings = (await client.get(f"{path}/mappings")).json()["items"]
    mapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": upload_response.json()["preview_version"],
            "mappings": [
                {
                    "mapping_id": item["mapping_id"],
                    "account_id": main
                    if item["source_account_name"] == "Демо: основной"
                    else savings,
                }
                for item in mappings
            ],
        },
    )
    assert mapped.status_code == 200, mapped.text
    decisions = [
        {
            "movement_id": refund["movement_id"],
            "selection": {
                "kind": "refund",
                "refund": {
                    "operation": "link",
                    "original": {"movement_id": purchase["movement_id"]},
                },
            },
        },
        {
            "movement_id": groceries["movement_id"],
            "selection": {"kind": "expense", "category_id": category_id},
        },
        {
            "movement_id": sides["outgoing"]["movement_id"],
            "selection": {
                "kind": "transfer",
                "own_accounts": True,
                "counterpart": {"movement_id": sides["incoming"]["movement_id"]},
            },
        },
    ]
    invalid = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json=match_decisions
        | {
            "expected_preview_version": mapped.json()["preview_version"],
            "financial_decisions": [
                *decisions[:2],
                {
                    "movement_id": purchase["movement_id"],
                    "selection": {"kind": "income"},
                },
            ],
        },
    )
    assert invalid.status_code == 422, invalid.text
    assert (await client.get(path)).json() == mapped.json()
    saved = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json=match_decisions
        | {
            "expected_preview_version": mapped.json()["preview_version"],
            "financial_decisions": decisions,
        },
    )
    assert saved.status_code == 200, saved.text
    reviewed = saved.json()
    assert reviewed["summary"]["warning_row_count"] == 3
    assert "unclassified_movement" not in {
        item["code"] for item in reviewed["summary"]["warnings"]
    }
    rows = (await client.get(f"{path}/rows")).json()["items"]
    movements = {
        move["movement_id"]: move["proposal"]
        for row in rows
        for move in row["movements"]
    }
    assert {
        movement_id
        for movement_id, proposal in movements.items()
        if "missing_category" in {warning["code"] for warning in proposal["warnings"]}
    } == {
        purchase["movement_id"],
        refund["movement_id"],
        by_row["Доходы", 3][0]["movement_id"],
    }
    assert (
        movements[refund["movement_id"]]["financial_effect"]["category_origin"]
        == "inherited"
    )
    assert (
        movements[sides["incoming"]["movement_id"]]["financial_effect"]["kind"]
        == "transfer"
    )
    accepted = await client.post(
        path.removesuffix("/preview") + "/confirm",
        headers=headers(client),
        json={
            "expected_preview_version": reviewed["preview_version"],
            "preview_digest": reviewed["preview_digest"],
            "confirm_source": True,
        },
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()["accepted_result"]
    accepted_ids = {
        row["movement_id"]: row["transaction_id"] for row in result["movements"]
    }
    assert result["linked_count"] == 2 * int(link_purchase)
    assert result["inserted_count"] == 7 - 2 * int(link_purchase)
    assert result["refunds"] == [
        {
            "transaction_id": accepted_ids[refund["movement_id"]],
            "original_transaction_id": accepted_ids[purchase["movement_id"]],
        }
    ]
    assert (
        result["transfer_links"][0]["incoming_transaction_id"]
        == accepted_ids[sides["incoming"]["movement_id"]]
    )
    states = {row["transaction_id"]: row["state"] for row in result["classifications"]}
    assert states[accepted_ids[groceries["movement_id"]]]["category_id"] == category_id
    assert states[accepted_ids[groceries["movement_id"]]]["category_origin"] == "manual"
    assert (
        states[accepted_ids[fee["movement_id"]]]["categorization_rule_id"]
        == rule.json()["id"]
    )
    assert states[accepted_ids[fee["movement_id"]]]["category_origin"] == "rule"
    assert states[accepted_ids[sides["outgoing"]["movement_id"]]][
        "revision"
    ] == 1 + int(link_purchase)
    replay = await client.post(
        confirm_url(path),
        headers=headers(client),
        json=confirm_payload(Preview.model_validate(reviewed)),
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == accepted.json()
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transfer_links")) == 1


async def test_failed_confirm_commit_rolls_back_book(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Rollback"))
    path, published, _ = await map_workbook(client, target)
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        fixture = await book(connection, owner=owner, account=target, accept=False)
        history = await confirmation(
            connection, fixture, start="2026-09-01", end="2026-12-01"
        )
    rows = (await client.get(path + "/rows")).json()["items"]
    movement = next(row["movements"][0] for row in rows if row["sheet"] == "Расходы")
    saved = await client.patch(
        path + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": published.preview_version,
            "financial_decisions": [
                {
                    "movement_id": movement["movement_id"],
                    "selection": {"kind": "transfer", "own_accounts": True},
                }
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    before = saved.json()

    async def inconsistent_audit(*args: object, **kwargs: object) -> UUID:
        from typing import Any, cast

        from financeiq.shared.financial_evidence import ActionEvidence

        evidence = cast(ActionEvidence, kwargs["evidence"])
        kwargs["evidence"] = evidence.model_copy(
            update={"result": evidence.result | {"transaction_ids": []}}
        )
        return await insert_financial_action(*cast(Any, args), **cast(Any, kwargs))

    monkeypatch.setattr(
        confirmation_service, "insert_financial_action", inconsistent_audit
    )
    failed = await client.post(
        path.removesuffix("/preview") + "/confirm",
        headers=headers(client),
        json={
            "expected_preview_version": before["preview_version"],
            "preview_digest": before["preview_digest"],
            "confirm_source": True,
        },
    )
    assert failed.status_code == 500, failed.text
    assert failed.json()["error"]["code"] == "internal_error"
    assert (await client.get(path)).json() == before
    async with financial_engine.connect() as connection:
        for table in (
            "transactions",
            "transfer_links",
            "financial_action_transactions",
        ):
            assert await connection.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_actions WHERE action_type='import_confirm'"
                )
            )
            == 0
        )
        assert await connection.scalar(
            text(
                "SELECT revocation_action_id IS NULL FROM history_confirmations WHERE id=:id"
            ),
            {"id": history},
        )
        assert (
            await connection.scalar(
                text("SELECT facts_version FROM accounts WHERE id=:id"), {"id": target}
            )
            == 0
        )


async def test_confirm_accepts_unlinked_refund_and_one_side_of_unequal_transfer(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
) -> None:
    client, _ = clients
    primary = await account(client, "Unequal primary")
    savings = await account(client, "Unequal savings")
    uploaded = await upload(client, "unequal_transfer")
    assert uploaded.status_code == 201, uploaded.text
    path = uploaded.headers["location"]
    mapping_items = (await client.get(path + "/mappings")).json()["items"]
    published = await client.put(
        path + "/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": uploaded.json()["preview_version"],
            "mappings": [
                {
                    "mapping_id": item["mapping_id"],
                    "account_id": primary
                    if item["source_account_name"] == "Демо: основной"
                    else savings,
                }
                for item in mapping_items
            ],
        },
    )
    assert published.status_code == 200, published.text
    rows = (await client.get(path + "/rows")).json()["items"]
    transfer = next(row for row in rows if row["sheet"] == "Переводы")
    sides = {move["side"]: move["movement_id"] for move in transfer["movements"]}
    refund = next(
        row["movements"][0]["movement_id"]
        for row in rows
        if (row["sheet"], row["row_number"]) == ("Доходы", 4)
    )
    invalid = await client.patch(
        path + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": published.json()["preview_version"],
            "financial_decisions": [
                {
                    "movement_id": sides["outgoing"],
                    "selection": {"kind": "transfer", "own_accounts": True},
                }
            ],
        },
    )
    assert invalid.status_code == 422, invalid.text
    saved = await client.patch(
        path + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": published.json()["preview_version"],
            "financial_decisions": [
                {
                    "movement_id": sides["incoming"],
                    "selection": {"kind": "transfer", "own_accounts": True},
                },
                {
                    "movement_id": refund,
                    "selection": {
                        "kind": "refund",
                        "refund": {
                            "operation": "confirm_unlinked",
                            "unlinked_refund": True,
                            "unverified_limit": True,
                        },
                    },
                },
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    summary = saved.json()["summary"]
    assert summary["warning_row_count"] == 6
    assert {"missing_category", "unclassified_movement", "unmatched_transfer"} <= {
        item["code"] for item in summary["warnings"]
    }
    response = await client.post(
        path.removesuffix("/preview") + "/confirm",
        headers=headers(client),
        json={
            "expected_preview_version": saved.json()["preview_version"],
            "preview_digest": saved.json()["preview_digest"],
            "confirm_source": True,
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["accepted_result"]
    transaction_ids = {
        row["movement_id"]: row["transaction_id"] for row in result["movements"]
    }
    states = {row["transaction_id"]: row["state"] for row in result["classifications"]}
    assert states[transaction_ids[sides["outgoing"]]]["kind"] == "unclassified"
    assert states[transaction_ids[refund]]["category_origin"] == "manual"
    assert result["transfer_links"][0]["outgoing_transaction_id"] is None
    assert result["refunds"] == [
        {"transaction_id": transaction_ids[refund], "original_transaction_id": None}
    ]


@pytest.mark.parametrize("competing", ["archive", "cancel"])
@pytest.mark.parametrize("first", ["confirm", "competing"])
async def test_confirm_serializes_with_archive_and_selected_fact_cancellation(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    competing: str,
    first: str,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Concurrent Confirm"))
    path, published, mappings = await map_workbook(client, target)
    rows = (await client.get(path + "/rows")).json()["items"]
    movement = next(row["movements"][0] for row in rows if row["sheet"] == "Расходы")
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        prior = await book(
            connection,
            (movement["amount"],),
            owner=owner,
            account=target,
            occurred_on=movement["occurred_on"],
        )
    refreshed = await client.put(
        path + "/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": published.preview_version,
            "mappings": mappings,
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    saved = await client.patch(
        path + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": refreshed.json()["preview_version"],
            "decisions": [
                {
                    "movement_id": movement["movement_id"],
                    "decision": "link",
                    "fact_id": str(prior.facts[0]),
                }
            ],
        },
    )
    assert saved.status_code == 200, saved.text

    async def confirm() -> httpx.Response:
        return await client.post(
            path.removesuffix("/preview") + "/confirm",
            headers=headers(client),
            json={
                "expected_preview_version": saved.json()["preview_version"],
                "preview_digest": saved.json()["preview_digest"],
                "confirm_source": True,
            },
        )

    async def compete(connection: AsyncConnection) -> None:
        if competing == "archive":
            await archive_account(connection, prior)
        else:
            await cancel(connection, prior)

    if first == "competing":
        async with financial_engine.begin() as connection:
            await compete(connection)
            request = asyncio.create_task(confirm())
            await wait_for_confirm_lock(connection, request)
        response = await request
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "stale_preview"
        return

    holder: asyncio.Future[AsyncConnection] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def accept_after_competitor(
        session: AsyncSession, user_id: UUID, attempt_id: UUID, action_id: UUID
    ) -> AttemptView:
        holder.set_result(await session.connection())
        await release.wait()
        return await accept_attempt(session, user_id, attempt_id, action_id)

    monkeypatch.setattr(confirmation_service, "accept_attempt", accept_after_competitor)
    request = asyncio.create_task(confirm())
    async with asyncio.timeout(5):
        connection = await holder

    async def commit_competitor() -> None:
        async with financial_engine.begin() as other:
            await compete(other)

    writer = asyncio.create_task(commit_competitor())
    try:
        await wait_for_confirm_lock(connection, writer)
    finally:
        release.set()
    accepted = await request
    assert accepted.status_code == 200, accepted.text
    if competing == "cancel":
        with pytest.raises(DBAPIError) as caught:
            await writer
        assert getattr(caught.value.orig, "sqlstate", None) == "23514"
    else:
        await writer


async def wait_for_confirm_lock(
    holder: AsyncConnection, task: asyncio.Task[object]
) -> None:
    async with asyncio.timeout(4):
        while not await holder.scalar(
            text("""
            SELECT EXISTS (SELECT 1 FROM pg_locks
                WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))
        """)
        ):
            assert not task.done(), "Confirm check did not wait for the owner lock."
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("second_book", ["same", "overlapping", "disjoint"])
async def test_parallel_confirms_serialize_on_the_same_account(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    second_book: str,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Shared account"))
    first_path, first_preview, first_mappings = await map_workbook(client, target)
    if second_book == "same":
        second_path, second_preview, mappings = (
            first_path,
            first_preview,
            first_mappings,
        )
    else:
        case = (
            "reordered_sheets"
            if second_book == "overlapping"
            else workbook_with_shifted_dates(-365)
        )
        second_path, second_preview, mappings = await map_workbook(client, target, case)

    holder: asyncio.Future[AsyncConnection] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def hold_first_confirm(
        session: AsyncSession, user_id: UUID, attempt_id: UUID, action_id: UUID
    ) -> AttemptView:
        if attempt_id == first_preview.attempt_id:
            holder.set_result(await session.connection())
            await release.wait()
        return await accept_attempt(session, user_id, attempt_id, action_id)

    monkeypatch.setattr(confirmation_service, "accept_attempt", hold_first_confirm)
    second_app = create_app()
    async with (
        second_app.router.lifespan_context(second_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=second_app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
            cookies=client.cookies,
        ) as parallel,
        asyncio.TaskGroup() as tasks,
    ):
        first = tasks.create_task(
            client.post(
                confirm_url(first_path),
                json=confirm_payload(first_preview),
                headers=headers(client),
            )
        )
        async with asyncio.timeout(5):
            connection = await holder
        second = tasks.create_task(
            parallel.post(
                confirm_url(second_path),
                json=confirm_payload(second_preview),
                headers=headers(parallel),
            )
        )
        try:
            await wait_for_confirm_lock(connection, second)
        finally:
            release.set()

    accepted = first.result()
    competing = second.result()
    assert accepted.status_code == 200, accepted.text
    first_result = accepted.json()["accepted_result"]
    if second_book == "same":
        assert competing.status_code == 200, competing.text
        assert competing.json() == accepted.json()
    elif second_book == "disjoint":
        assert competing.status_code == 200, competing.text
        assert competing.json()["accepted_result"]["linked_count"] == 0
    else:
        assert competing.status_code == 409, competing.text
        assert competing.json()["error"]["code"] == "stale_preview"
        unchanged = await client.get(second_path)
        assert Preview.model_validate(unchanged.json()) == second_preview

    expected_facts = first_result["inserted_count"]
    if second_book == "disjoint":
        expected_facts += competing.json()["accepted_result"]["inserted_count"]
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == (
            expected_facts
        )
        assert await connection.scalar(
            text(
                "SELECT count(*) FROM financial_actions WHERE action_type='import_confirm'"
            )
        ) == (2 if second_book == "disjoint" else 1)

    if second_book != "overlapping":
        return

    refreshed = await client.put(
        f"{second_path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": second_preview.preview_version,
            "mappings": mappings,
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    rows = (await client.get(f"{second_path}/rows")).json()["items"]
    decisions = []
    for row in rows:
        for move in row["movements"]:
            group = move["proposal"]["match_group_id"]
            response = await client.get(
                f"{second_path}/matches/{group}",
                params={"movement_id": move["movement_id"]},
            )
            assert response.status_code == 200, response.text
            (candidate,) = response.json()["items"]
            decisions.append(
                {
                    "movement_id": move["movement_id"],
                    "decision": "link",
                    "fact_id": candidate["fact_id"],
                }
            )
    saved = await client.patch(
        f"{second_path}/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": refreshed.json()["preview_version"],
            "decisions": decisions,
        },
    )
    assert saved.status_code == 200, saved.text
    linked = await client.post(
        confirm_url(second_path),
        json=confirm_payload(Preview.model_validate(saved.json())),
        headers=headers(client),
    )
    assert linked.status_code == 200, linked.text
    result = linked.json()["accepted_result"]
    assert result["inserted_count"] == 0
    assert {move["transaction_id"] for move in result["movements"]} == {
        move["transaction_id"] for move in first_result["movements"]
    }
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == (
            expected_facts
        )


@pytest.mark.parametrize(
    "change",
    [
        "source",
        "candidate",
        "archive",
        "category",
        "unrelated_rule",
        "legacy",
        "fingerprint",
    ],
)
async def test_confirm_rechecks_saved_preview(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    change: str,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Main"))
    path, published, mappings = await map_workbook(client, target)
    async with financial_engine.connect() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        other = await connection.scalar(
            text("SELECT id FROM users WHERE id<>:id"), {"id": owner}
        )
    assert isinstance(owner, UUID)
    assert isinstance(other, UUID)
    checked = await verify_preview(financial_engine, owner, published)
    assert len(checked.movements) == 7
    assert {movement.decision for movement in checked.movements} == {"insert"}
    with pytest.raises(PreviewNotFound):
        await verify_preview(financial_engine, other, published)
    with pytest.raises(PreviewNotFound):
        await verify_preview(
            financial_engine,
            owner,
            published.model_copy(update={"attempt_id": uuid4()}),
        )
    with pytest.raises(PreviewConflict, match="preview_unavailable"):
        await verify_preview(financial_engine, owner, published, confirm_source=False)
    with pytest.raises(PreviewConflict, match="stale_preview"):
        await verify_preview(
            financial_engine,
            owner,
            published.model_copy(update={"preview_digest": "00" * 32}),
        )
    with pytest.raises(PreviewConflict, match="stale_preview"):
        await verify_preview(
            financial_engine, owner, published.model_copy(update={"preview_version": 1})
        )

    if change == "archive":
        archived = await client.post(
            f"/api/v1/accounts/{target}/archive",
            headers=headers(client),
            json={"request_id": str(uuid4())},
        )
        assert archived.status_code == 200, archived.text
    elif change in ("category", "unrelated_rule"):
        async with financial_engine.connect() as connection:
            category = await connection.scalar(
                text(
                    "SELECT id FROM categories WHERE user_id=:id AND kind='expense' LIMIT 1"
                ),
                {"id": owner},
            )
        rule = await client.post(
            "/api/v1/categorization-rules",
            headers=headers(client),
            json={
                "category_id": str(category),
                "pattern": "Продукты" if change == "category" else "Unrelated expense",
                "priority": 1,
            },
        )
        assert rule.status_code == 201, rule.text
    elif change == "candidate":
        async with asyncio.TaskGroup() as tasks:
            async with financial_engine.begin() as connection:
                await book(connection, ("-1000.00",), owner=owner, account=target)

                async def expect_stale() -> None:
                    with pytest.raises(PreviewConflict, match="stale_preview"):
                        await verify_preview(financial_engine, owner, published)

                task = tasks.create_task(expect_stale())
                await wait_for_confirm_lock(connection, task)
    else:
        async with financial_engine.begin() as connection:
            if change == "legacy":
                await connection.execute(
                    text("""
                        UPDATE import_attempts
                        SET preview_plan=preview_plan-'source_digest',
                            preview_version=preview_version+1, preview_digest=:digest
                        WHERE id=:id
                    """),
                    {"id": published.attempt_id, "digest": b"\x02" * 32},
                )
            elif change == "fingerprint":
                await connection.execute(
                    text("""
                        UPDATE import_movements SET fingerprint=:fingerprint WHERE attempt_id=:id
                    """),
                    {"id": published.attempt_id, "fingerprint": bytes(32)},
                )
            else:
                await connection.execute(
                    text("""
                        UPDATE import_rows SET source_values=source_values || '{"tags":"changed"}'
                        WHERE attempt_id=:id AND sheet_name='Расходы'
                    """),
                    {"id": published.attempt_id},
                )
    current = Preview.model_validate((await client.get(path)).json())
    async with financial_engine.connect() as connection:
        financial_count = await connection.scalar(
            text("SELECT count(*) FROM financial_actions")
        )
    if change == "unrelated_rule":
        assert await verify_preview(financial_engine, owner, current) == checked
    else:
        with pytest.raises(PreviewConflict, match="stale_preview"):
            await verify_preview(financial_engine, owner, current)
    assert Preview.model_validate((await client.get(path)).json()) == current
    async with financial_engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT count(*) FROM financial_actions"))
            == financial_count
        )
    if change in ("legacy", "fingerprint"):
        refreshed = await client.put(
            f"{path}/mappings",
            headers=headers(client),
            json={
                "mappings": mappings,
                "expected_preview_version": current.preview_version,
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        updated = Preview.model_validate(refreshed.json())
        assert (updated.preview_digest != current.preview_digest) == (
            change == "legacy"
        )
        assert updated.expires_at == current.expires_at
        await verify_preview(financial_engine, owner, updated)


@pytest.mark.parametrize("accept", [False, True])
async def test_confirm_accepts_all_links_and_rejects_changed_candidate(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    accept: bool,
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Main"))
    path, published, mappings = await map_workbook(client, target)
    all_movements = [
        move
        for row in (await client.get(f"{path}/rows")).json()["items"]
        for move in row["movements"]
    ]
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        assert isinstance(owner, UUID)
        books = [
            await book(
                connection,
                (move["amount"],),
                owner=owner,
                account=target,
                occurred_on=move["occurred_on"],
            )
            for move in all_movements
        ]
    mapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": published.preview_version,
            "mappings": mappings,
        },
    )
    assert mapped.status_code == 200, mapped.text
    pending = Preview.model_validate(mapped.json())
    with pytest.raises(PreviewConflict, match="preview_unavailable"):
        await verify_preview(financial_engine, owner, pending)
    saved = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": pending.preview_version,
            "decisions": [
                {
                    "movement_id": move["movement_id"],
                    "decision": "link",
                    "fact_id": str(origin.facts[0]),
                }
                for move, origin in zip(all_movements, books, strict=True)
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    ready = Preview.model_validate(saved.json())
    result = await verify_preview(financial_engine, owner, ready)
    assert {movement.decision for movement in result.movements} == {"link"}
    assert {movement.selected_fact_id for movement in result.movements} == {
        origin.facts[0] for origin in books
    }
    async with financial_engine.connect() as connection:
        assert await connection.scalar(
            text("SELECT count(*) FROM transactions")
        ) == len(books)
        assert await connection.scalar(
            text("SELECT count(*) FROM financial_actions")
        ) == len(books)

    if accept:
        response = await client.post(
            path.removesuffix("/preview") + "/confirm",
            headers=headers(client),
            json={
                "expected_preview_version": ready.preview_version,
                "preview_digest": ready.preview_digest,
                "confirm_source": True,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["accepted_result"]["inserted_count"] == 0
        assert response.json()["accepted_result"]["linked_count"] == len(books)
        async with financial_engine.connect() as connection:
            assert await connection.scalar(
                text("SELECT facts_version FROM accounts WHERE id=:id"), {"id": target}
            ) == len(books)
        return

    async with financial_engine.begin() as connection:
        await classify(connection, books[0], books[0].facts[0])
    with pytest.raises(PreviewConflict, match="stale_preview"):
        await verify_preview(financial_engine, owner, ready)

    refreshed = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={"expected_preview_version": ready.preview_version, "mappings": mappings},
    )
    assert refreshed.status_code == 200, refreshed.text
    saved = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": refreshed.json()["preview_version"],
            "decisions": [
                {
                    "movement_id": all_movements[0]["movement_id"],
                    "decision": "link",
                    "fact_id": str(books[0].facts[0]),
                },
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    ready = Preview.model_validate(saved.json())
    await verify_preview(financial_engine, owner, ready)
    async with financial_engine.begin() as connection:
        await cancel(connection, books[0])
    with pytest.raises(PreviewConflict, match="stale_preview"):
        await verify_preview(financial_engine, owner, ready)


def use_near_expiry(
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def near_expiry(
        content_type: str | None,
        stream: AsyncIterator[bytes],
        *,
        storage: WorkbookStorage,
    ) -> AsyncIterator[ReceivedWorkbook]:
        async with receive_workbook(content_type, stream, storage=storage) as workbook:
            async with financial_engine.connect() as connection:
                now = await connection.scalar(text("SELECT clock_timestamp()"))
            assert isinstance(now, datetime)
            yield replace(
                workbook, received_at=now - timedelta(days=1) + timedelta(seconds=8)
            )

    monkeypatch.setattr(import_router, "receive_workbook", near_expiry)


async def wait_for_expiry(connection: AsyncConnection, expires_at: datetime) -> None:
    await connection.execute(
        text("""
            SELECT pg_sleep(GREATEST(0, EXTRACT(EPOCH FROM
                (CAST(:expiry AS timestamptz) - clock_timestamp()))))
        """),
        {"expiry": expires_at},
    )


async def test_confirm_rejects_preview_expired_while_waiting(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_near_expiry(financial_engine, monkeypatch)
    client, _ = clients
    target = UUID(await account(client, "Main"))
    path, published, _ = await map_workbook(client, target)
    async with asyncio.TaskGroup() as tasks:
        async with financial_engine.begin() as holder:
            owner = await holder.scalar(
                text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
            )
            assert isinstance(owner, UUID)
            await holder.execute(
                text("SELECT public.lock_financial_owner(:id)"), {"id": owner}
            )
            assert await holder.scalar(
                text("SELECT clock_timestamp() < :expiry"),
                {"expiry": published.expires_at},
            )

            async def expect_expiry() -> None:
                with pytest.raises(PreviewConflict, match="preview_unavailable"):
                    await verify_preview(financial_engine, owner, published)

            task = tasks.create_task(expect_expiry())
            await wait_for_confirm_lock(holder, task)
            await wait_for_expiry(holder, published.expires_at)
    assert (await client.get(path)).json()["status"] == "expired"


@pytest.mark.parametrize("confirm_first", [True, False])
async def test_confirm_and_cleanup_serialize_at_expiry(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    confirm_first: bool,
) -> None:
    use_near_expiry(financial_engine, monkeypatch)
    client, _ = clients
    target = UUID(await account(client, "Main"))
    path, published, _ = await map_workbook(client, target)
    locked: asyncio.Future[AsyncConnection] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def pause_with_lock(session: AsyncSession) -> None:
        locked.set_result(await session.connection())
        await release.wait()

    async def pause_accept(
        session: AsyncSession, user_id: UUID, attempt_id: UUID, action_id: UUID
    ) -> AttemptView:
        await pause_with_lock(session)
        return await accept_attempt(session, user_id, attempt_id, action_id)

    async def pause_purge(session: AsyncSession, attempt: ImportAttempt) -> None:
        await pause_with_lock(session)
        await purge_attempt(session, attempt)

    async def clean() -> bool:
        return await import_cleanup.clean_imports_once(
            create_session_factory(financial_engine),
            ImportAdmission(),
            WorkbookStorage(tmp_path / "cleanup"),
        )

    async def confirm() -> httpx.Response:
        return await client.post(
            confirm_url(path), headers=headers(client), json=confirm_payload(published)
        )

    async with asyncio.TaskGroup() as tasks:
        try:
            if confirm_first:
                monkeypatch.setattr(
                    confirmation_service, "accept_attempt", pause_accept
                )
                confirmation = tasks.create_task(confirm())
                async with asyncio.timeout(4):
                    holder = await locked
                await wait_for_expiry(holder, published.expires_at)
                cleanup = tasks.create_task(clean())
                await wait_for_confirm_lock(holder, cleanup)
            else:
                monkeypatch.setattr(import_cleanup, "purge_attempt", pause_purge)
                async with financial_engine.connect() as observer:
                    await wait_for_expiry(observer, published.expires_at)
                cleanup = tasks.create_task(clean())
                async with asyncio.timeout(4):
                    holder = await locked
                confirmation = tasks.create_task(confirm())
                await wait_for_confirm_lock(holder, confirmation)
        finally:
            release.set()

    assert cleanup.result()
    if confirm_first:
        assert confirmation.result().status_code == 200
        assert (await client.get(path)).json() == confirmation.result().json()
    else:
        assert confirmation.result().status_code == 409
        assert (await client.get(path)).json()["status"] == "expired"
        async with financial_engine.connect() as observer:
            assert await observer.scalar(text("SELECT count(*) FROM transactions")) == 0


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
    assert mapped.json()["summary"]["warning_row_count"] == 6
    assert [warning["code"] for warning in mapped.json()["summary"]["warnings"]].count(
        "unclassified_movement"
    ) == 1
    sides = next(row["movements"] for row in rows if len(row["movements"]) == 2)
    for side in sides:
        assert side["proposal"]["kind"] == "unclassified"
        assert [warning["code"] for warning in side["proposal"]["warnings"]] == [
            "unclassified_movement"
        ]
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
    ("case", "status", "code"),
    [
        (b"", 422, "empty_file"),
        ("upload_size_exceeded", 413, "file_too_large"),
    ],
)
async def test_upload_rejects_empty_or_oversized_file_before_creating_attempt(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    case: str | bytes,
    status: int,
    code: str,
) -> None:
    client, _ = clients
    response = await upload(client, case)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert "location" not in response.headers
    assert (await client.get(IMPORTS)).json() == {"items": [], "next_cursor": None}


@pytest.mark.parametrize(
    ("case", "status", "issue_code"),
    [
        ("empty_workbook", "preview", "empty_workbook"),
        ("truncated_zip", "rejected", "invalid_workbook"),
        ("late_invalid_headers", "rejected", "invalid_headers"),
        ("source_rows_exceeded", "rejected", "source_row_limit"),
        ("partial_hidden_row", "preview", None),
        ("invalid_transfer_side", "preview", None),
    ],
)
async def test_import_exposes_diagnostics_and_blocks_confirm(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    case: str,
    status: str,
    issue_code: str | None,
) -> None:
    client, _ = clients
    response = await upload(client, case)
    assert response.status_code == 201, response.text
    path = response.headers["location"]
    published = Preview.model_validate(response.json())
    assert published.status == status
    if issue_code is not None:
        assert published.issue is not None
        assert published.issue.code == issue_code
        assert published.issue.reason and published.issue.action
        assert published.issue.row is None
    else:
        assert published.issue is None
        diagnostic = CASES[case].diagnostic
        assert diagnostic is not None
        rows = (await client.get(f"{path}/rows")).json()["items"]
        (broken,) = (row for row in rows if row["errors"])
        assert (broken["sheet"], broken["row_number"]) == (
            diagnostic.sheet,
            diagnostic.row,
        )
        (error,) = broken["errors"]
        assert (error["sheet"], error["row"], error["field"], error["side"]) == (
            diagnostic.sheet,
            diagnostic.row,
            diagnostic.field,
            diagnostic.side,
        )
        assert error["reason"] and error["action"]
        assert not broken["movements"]
        assert any(row["movements"] for row in rows)
        assert published.summary is not None
        assert published.summary.invalid_row_count == 1
        assert published.summary.required_actions == ["fix_source"]
        assert published.summary.totals is None

    if status == "rejected":
        assert published.summary is None
        assert published.preview_digest is None
    elif case == "empty_workbook":
        assert published.summary is not None
        assert (
            published.summary.source_row_count == published.summary.movement_count == 0
        )

    denied = await client.post(
        confirm_url(path),
        headers=headers(client),
        json={
            "expected_preview_version": published.preview_version or 1,
            "preview_digest": published.preview_digest or "0" * 64,
            "confirm_source": True,
        },
    )
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "preview_unavailable"
    assert published.accepted_result is None
    assert (await client.get(path)).json() == response.json()
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 0
        assert (
            await connection.scalar(
                text(
                    "SELECT count(*) FROM financial_actions WHERE action_type='import_confirm'"
                )
            )
            == 0
        )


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
    assert fact["match"] == "similar"
    payload = {
        "expected_preview_version": mapped.json()["preview_version"],
        "decisions": [
            {
                "movement_id": move["movement_id"],
                "decision": "link",
                "fact_id": fact["fact_id"],
            }
        ],
    }
    async with financial_engine.begin() as connection:
        await cancel(connection, existing)
    stale = await client.patch(
        f"{path}/decisions", json=payload, headers=headers(client)
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "stale_preview"
    assert (await client.get(path)).json() == mapped.json()
    refreshed = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": mapped.json()["preview_version"],
            "mappings": [
                {"mapping_id": item["mapping_id"], "account_id": target}
                for item in mappings
            ],
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    found = await client.get(
        f"{path}/matches/{group}", params={"movement_id": move["movement_id"]}
    )
    assert found.status_code == 200, found.text
    historical = found.json()["items"][0]
    assert historical["fact_id"] == fact["fact_id"]
    assert historical["match"] == "cancelled"
    assert historical["cancellation_id"] is not None
    assert historical["warning"]["code"] == "cancelled_match"
    pending = Preview.model_validate(refreshed.json())
    denied = await client.post(
        confirm_url(path), headers=headers(client), json=confirm_payload(pending)
    )
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "preview_unavailable"
    payload["expected_preview_version"] = refreshed.json()["preview_version"]
    cancelled = await client.patch(
        f"{path}/decisions", json=payload, headers=headers(client)
    )
    assert cancelled.status_code == 422, cancelled.text
    assert cancelled.json()["error"]["issues"][0]["code"] == "invalid_candidate"
    payload["decisions"] = [{"movement_id": move["movement_id"], "decision": "insert"}]
    inserted = await client.patch(
        f"{path}/decisions", json=payload, headers=headers(client)
    )
    assert inserted.status_code == 200, inserted.text
    assert inserted.json()["summary"]["pending_count"] == 0
    reviewed = Preview.model_validate(inserted.json())
    accepted = await client.post(
        confirm_url(path), headers=headers(client), json=confirm_payload(reviewed)
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["batch_id"] != str(existing.batch)
    new_fact = next(
        item
        for item in accepted.json()["accepted_result"]["movements"]
        if item["movement_id"] == move["movement_id"]
    )
    assert new_fact["decision"] == "insert"
    assert new_fact["transaction_id"] != historical["fact_id"]


async def test_match_decisions_are_atomic_and_retained_by_unchanged_group(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient], financial_engine: AsyncEngine
) -> None:
    client, other = clients
    checking = UUID(await account(client, "Checking"))
    savings = UUID(await account(client, "Savings"))
    new_savings = await account(client, "New savings")
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": checking}
        )
        purchase = await book(connection, ("-1000.00",), owner=owner, account=checking)
        outgoing = await book(
            connection,
            ("-1000.00",),
            owner=owner,
            account=checking,
            occurred_on="2026-10-02",
        )
        incoming = await book(
            connection,
            ("1000.00",),
            owner=owner,
            account=savings,
            occurred_on="2026-10-02",
        )
        await book(
            connection,
            ("1000.00",),
            owner=owner,
            account=UUID(new_savings),
            occurred_on="2026-10-02",
        )

    workbook = workbook_with_repeated_purchases()
    uploaded = await upload(client, workbook)
    assert uploaded.status_code == 201, uploaded.text
    path = uploaded.headers["location"]
    mapping_items = (await client.get(f"{path}/mappings")).json()["items"]
    mappings = [
        {
            "mapping_id": item["mapping_id"],
            "account_id": str(
                checking if item["source_account_name"] == "Демо: основной" else savings
            ),
        }
        for item in mapping_items
    ]
    mapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "mappings": mappings,
            "expected_preview_version": uploaded.json()["preview_version"],
        },
    )
    assert mapped.status_code == 200, mapped.text
    before = mapped.json()
    rows = (await client.get(f"{path}/rows")).json()["items"]
    first, second = [row["movements"][0] for row in rows if row["sheet"] == "Расходы"]
    sides = {
        move["side"]: move
        for row in rows
        if row["sheet"] == "Переводы"
        for move in row["movements"]
    }
    assert before["summary"]["pending_count"] == 4
    first_link = {
        "movement_id": first["movement_id"],
        "decision": "link",
        "fact_id": str(purchase.facts[0]),
    }
    payload = {
        "expected_preview_version": before["preview_version"],
        "decisions": [first_link],
    }

    denied = await other.patch(
        f"{path}/decisions", json=payload, headers=headers(other)
    )
    missing = await other.patch(
        f"{IMPORTS}/attempts/{uuid4()}/preview/decisions",
        json=payload,
        headers=headers(other),
    )
    assert denied.status_code == missing.status_code == 404
    assert denied.json() == missing.json()
    assert (await client.patch(f"{path}/decisions", content=b"bad")).status_code == 403
    duplicate = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json=payload
        | {
            "decisions": [
                first_link,
                first_link | {"movement_id": second["movement_id"]},
            ],
        },
    )
    assert duplicate.status_code == 422, duplicate.text
    assert duplicate.json()["error"]["issues"][0]["code"] == "duplicate_link"
    assert (await client.get(path)).json() == before

    choices = [
        first_link,
        {"movement_id": second["movement_id"], "decision": "insert"},
        {
            "movement_id": sides["outgoing"]["movement_id"],
            "decision": "link",
            "fact_id": str(outgoing.facts[0]),
        },
        {
            "movement_id": sides["incoming"]["movement_id"],
            "decision": "link",
            "fact_id": str(incoming.facts[0]),
        },
    ]
    payload["decisions"] = choices
    # Separate admission registries let both commands reach PostgreSQL.
    second_app = create_app()
    async with (
        second_app.router.lifespan_context(second_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=second_app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
            cookies=client.cookies,
        ) as parallel,
    ):
        saved, stale = sorted(
            await asyncio.gather(
                client.patch(
                    f"{path}/decisions", json=payload, headers=headers(client)
                ),
                parallel.patch(
                    f"{path}/decisions", json=payload, headers=headers(parallel)
                ),
            ),
            key=lambda response: response.status_code,
        )
    assert saved.status_code == 200, saved.text
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "stale_preview"
    current = saved.json()
    assert saved.headers["cache-control"] == "no-store"
    assert current["preview_version"] == before["preview_version"] + 1
    assert current["preview_digest"] != before["preview_digest"]
    assert current["expires_at"] == before["expires_at"]
    assert current["summary"]["pending_count"] == 0
    assert current["summary"]["proposed_insert_count"] == 3
    assert current["summary"]["required_actions"] == ["confirm_source"]
    verified = await verify_preview(
        financial_engine, purchase.owner, Preview.model_validate(current)
    )
    assert {movement.decision for movement in verified.movements} == {"insert", "link"}
    assert (await upload(client, workbook)).json() == current
    same = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json=payload | {"expected_preview_version": current["preview_version"]},
    )
    assert same.json() == current
    moved = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": current["preview_version"],
            "decisions": [
                first_link | {"movement_id": second["movement_id"]},
                {"movement_id": first["movement_id"], "decision": "pending"},
            ],
        },
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["summary"]["pending_count"] == 1
    saved = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json=payload | {"expected_preview_version": moved.json()["preview_version"]},
    )
    assert saved.status_code == 200, saved.text
    current = saved.json()
    remapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "mappings": [
                item | {"account_id": new_savings}
                if item["account_id"] == str(savings)
                else item
                for item in mappings
            ],
            "expected_preview_version": current["preview_version"],
        },
    )
    assert remapped.status_code == 200, remapped.text
    assert remapped.json()["summary"]["pending_count"] == 1
    rows = (await client.get(f"{path}/rows")).json()["items"]
    displayed = {
        move["movement_id"]: move["proposal"]
        for row in rows
        for move in row["movements"]
    }
    for choice in choices[:3]:
        proposal = displayed[choice["movement_id"]]
        assert proposal["decision"] == choice["decision"]
        assert proposal["selected_fact_id"] == choice.get("fact_id")
    assert displayed[sides["incoming"]["movement_id"]]["decision"] == "pending"
    async with financial_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM transactions")) == 4
        assert (
            await connection.scalar(text("SELECT count(*) FROM financial_actions")) == 4
        )
        assert (
            await connection.scalar(text("SELECT count(*) FROM history_confirmations"))
            == 0
        )


async def test_two_identical_purchases_can_both_be_selected_for_insert(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient], financial_engine: AsyncEngine
) -> None:
    client, _ = clients
    target = await account(client, "Main")
    uploaded = await upload(client, workbook_with_repeated_purchases())
    assert uploaded.status_code == 201, uploaded.text
    path = uploaded.headers["location"]
    mappings = (await client.get(f"{path}/mappings")).json()["items"]
    mapped = await client.put(
        f"{path}/mappings",
        headers=headers(client),
        json={
            "expected_preview_version": uploaded.json()["preview_version"],
            "mappings": [
                {"mapping_id": item["mapping_id"], "account_id": target}
                for item in mappings
            ],
        },
    )
    assert mapped.status_code == 200, mapped.text
    assert mapped.json()["summary"]["pending_count"] == 2
    rows = (await client.get(f"{path}/rows")).json()["items"]
    purchases = [row for row in rows if row["sheet"] == "Расходы"]
    async with financial_engine.connect() as connection:
        category = await connection.scalar(
            text(
                "SELECT c.id FROM categories c JOIN accounts a ON c.user_id=a.user_id "
                "WHERE a.id=:account AND c.kind='expense' LIMIT 1"
            ),
            {"account": UUID(target)},
        )
    rule = await client.post(
        "/api/v1/categorization-rules",
        headers=headers(client),
        json={
            "category_id": str(category),
            "pattern": purchases[0]["source_values"]["comment"],
            "priority": 1,
        },
    )
    assert rule.status_code == 201, rule.text
    saved = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": mapped.json()["preview_version"],
            "decisions": [
                {
                    "movement_id": row["movements"][0]["movement_id"],
                    "decision": "insert",
                }
                for row in purchases
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["summary"]["pending_count"] == 0
    assert saved.json()["summary"]["proposed_insert_count"] == 6
    rows = (await client.get(f"{path}/rows")).json()["items"]
    proposals = [
        row["movements"][0]["proposal"] for row in rows if row["sheet"] == "Расходы"
    ]
    assert len(proposals) == 2
    for proposal in proposals:
        assert proposal["decision"] == "insert"
        assert proposal["selected_fact_id"] is None
        assert proposal["category"] == {
            "category_id": str(category),
            "rule_id": rule.json()["id"],
            "origin": "rule",
        }

    accepted = await client.post(
        confirm_url(path),
        headers=headers(client),
        json=confirm_payload(Preview.model_validate(saved.json())),
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()["accepted_result"]
    assert (result["inserted_count"], result["linked_count"]) == (6, 0)
    by_movement = {item["movement_id"]: item for item in result["movements"]}
    first, second = (
        by_movement[row["movements"][0]["movement_id"]] for row in purchases
    )
    assert first["decision"] == second["decision"] == "insert"
    assert first["transaction_id"] != second["transaction_id"]
    async with financial_engine.connect() as connection:
        facts = (
            await connection.execute(
                text(
                    "SELECT t.account_id, t.occurred_on, t.amount, a.currency_code "
                    "FROM transactions t JOIN accounts a ON a.id=t.account_id "
                    "WHERE t.id IN (:first, :second)"
                ),
                {
                    "first": UUID(first["transaction_id"]),
                    "second": UUID(second["transaction_id"]),
                },
            )
        ).all()
        first_fact, second_fact = facts
        assert first_fact == second_fact
        assert first_fact.account_id == UUID(target)
        assert first_fact.amount == Decimal("-1000.00")
        assert first_fact.currency_code == "RUB"


async def test_overlapping_workbook_links_one_purchase_and_inserts_the_other(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient], financial_engine: AsyncEngine
) -> None:
    client, _ = clients
    target = UUID(await account(client, "Overlap"))
    first_path, first_preview, _ = await map_workbook(client, target)
    first_rows = (await client.get(f"{first_path}/rows")).json()["items"]
    (original_purchase,) = (
        row["movements"][0]["movement_id"]
        for row in first_rows
        if (row["sheet"], row["row_number"]) == ("Расходы", 3)
    )
    first = await client.post(
        confirm_url(first_path),
        json=confirm_payload(first_preview),
        headers=headers(client),
    )
    assert first.status_code == 200, first.text
    first_result = first.json()["accepted_result"]
    original_id = next(
        move["transaction_id"]
        for move in first_result["movements"]
        if move["movement_id"] == original_purchase
    )
    original_url = f"/api/v1/transactions/{original_id}"
    original = (await client.get(original_url)).json()
    manual = await client.patch(
        original_url + "/category",
        headers=headers(client),
        json={
            "expected_revision": original["revision"],
            "request_id": str(uuid4()),
            "category_id": None,
        },
    )
    assert manual.status_code == 200, manual.text
    assert manual.json()["category_origin"] == "manual"
    async with financial_engine.begin() as connection:
        owner = await connection.scalar(
            text("SELECT user_id FROM accounts WHERE id=:id"), {"id": target}
        )
        category = await connection.scalar(
            text(
                "SELECT id FROM categories WHERE user_id=:id AND kind='expense' LIMIT 1"
            ),
            {"id": owner},
        )
        historical = await book(
            connection,
            ("-1000.00",),
            owner=owner,
            account=target,
            occurred_on="2026-10-01",
        )
        cancellation = await cancel(connection, historical)

    rule = await client.post(
        "/api/v1/categorization-rules",
        headers=headers(client),
        json={"category_id": str(category), "pattern": "new rule", "priority": 1},
    )
    assert rule.status_code == 201, rule.text
    changed = await client.patch(
        rule.headers["location"],
        headers=headers(client),
        json={"pattern": original["description"]},
    )
    assert changed.status_code == 200, changed.text
    assert (await upload(client, "approved")).json() == first.json()

    path, published, _ = await map_workbook(
        client, target, workbook_with_repeated_purchases()
    )
    assert published.batch_id != first_preview.batch_id
    assert published.summary is not None
    assert published.summary.pending_count == 6
    rows = (await client.get(f"{path}/rows")).json()["items"]
    decisions = []
    for row in rows:
        for movement in row["movements"]:
            movement_id = movement["movement_id"]
            group = movement["proposal"]["match_group_id"]
            matches = await client.get(
                f"{path}/matches/{group}", params={"movement_id": movement_id}
            )
            assert matches.status_code == 200, matches.text
            candidate, *history = matches.json()["items"]
            assert candidate["match"] == "exact"
            assert candidate["warning"] is None
            if row["sheet"] == "Расходы":
                assert candidate["fact_id"] == original_id
                (cancelled,) = history
                assert cancelled["fact_id"] == str(historical.facts[0])
                assert cancelled["match"] == "cancelled"
                assert cancelled["cancellation_id"] == str(cancellation)
                assert cancelled["warning"]["code"] == "cancelled_match"
                if row["row_number"] == 4:
                    decisions.append({"movement_id": movement_id, "decision": "insert"})
                    continue
            else:
                assert history == []
            decisions.append(
                {
                    "movement_id": movement_id,
                    "decision": "link",
                    "fact_id": candidate["fact_id"],
                }
            )

    saved = await client.patch(
        f"{path}/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": published.preview_version,
            "decisions": decisions,
        },
    )
    assert saved.status_code == 200, saved.text
    accepted = await client.post(
        confirm_url(path),
        headers=headers(client),
        json=confirm_payload(Preview.model_validate(saved.json())),
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()["accepted_result"]
    assert (result["inserted_count"], result["linked_count"]) == (1, 5)
    (new_id,) = (
        move["transaction_id"]
        for move in result["movements"]
        if move["decision"] == "insert"
    )
    assert new_id not in {move["transaction_id"] for move in first_result["movements"]}
    assert (await client.get(original_url)).json() == original | manual.json()

    async with financial_engine.connect() as connection:
        purchases = await connection.execute(
            text(
                "SELECT r.row_number, m.decision, m.result_transaction_id "
                "FROM import_movements m JOIN import_rows r ON r.id=m.row_id "
                "WHERE m.attempt_id=:attempt AND r.sheet_name='Расходы' "
                "ORDER BY r.row_number"
            ),
            {"attempt": published.attempt_id},
        )
        assert [tuple(purchase) for purchase in purchases] == [
            (3, "link", UUID(original_id)),
            (4, "insert", UUID(new_id)),
        ]
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM transactions WHERE cancelled_by_id IS NULL")
            )
            == 8
        )


async def test_same_workbook_can_be_confirmed_independently_by_each_owner(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient], financial_engine: AsyncEngine
) -> None:
    workbook = build_workbook("approved")
    batches: set[UUID] = set()
    attempts: set[UUID] = set()
    facts: set[UUID] = set()
    for client, label in zip(clients, ("First", "Other"), strict=True):
        target = UUID(await account(client, label))
        path, published, _ = await map_workbook(client, target, workbook)
        accepted = await client.post(
            confirm_url(path), json=confirm_payload(published), headers=headers(client)
        )
        assert accepted.status_code == 200, accepted.text
        result = accepted.json()["accepted_result"]
        assert (result["inserted_count"], result["linked_count"]) == (7, 0)
        history = await client.get(IMPORTS)
        assert history.status_code == 200, history.text
        (entry,) = history.json()["items"]
        assert entry["batch_id"] == str(published.batch_id)
        assert entry["latest_attempt"]["attempt_id"] == str(published.attempt_id)
        batches.add(published.batch_id)
        attempts.add(published.attempt_id)
        owner_facts = {UUID(move["transaction_id"]) for move in result["movements"]}
        facts.update(owner_facts)
        async with financial_engine.connect() as connection:
            persisted = await connection.scalars(
                text("SELECT id FROM transactions WHERE account_id=:account"),
                {"account": target},
            )
            assert set(persisted) == owner_facts

    assert len(batches) == len(attempts) == 2
    assert len(facts) == 14


async def test_expired_and_cancelled_reuploads_return_saved_state(
    clients: tuple[httpx.AsyncClient, httpx.AsyncClient],
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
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
    denied = await client.patch(
        expired.headers["location"] + "/decisions",
        headers=headers(client),
        json={
            "expected_preview_version": 1,
            "decisions": [{"movement_id": str(uuid4()), "decision": "insert"}],
        },
    )
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "preview_unavailable"
    cancelled_retry = repeated.headers["location"].removesuffix("/preview") + "/retry"
    parsing = asyncio.Event()
    proceed = asyncio.Event()

    async def hold_staging(
        sessions: Callable[[], AsyncSession],
        workbook: ReceivedWorkbook,
        *,
        user_id: UUID,
        attempt_id: UUID,
        deadline: float,
    ) -> WorkbookSummary | ParserIssue:
        parsing.set()
        await proceed.wait()
        return await staging.stage_workbook(
            sessions,
            workbook,
            user_id=user_id,
            attempt_id=attempt_id,
            deadline=deadline,
        )

    async def retry_with_lost_response() -> None:
        async def lose_created(response: httpx.Response) -> None:
            if response.status_code == 201:
                raise httpx.ReadError(
                    "Retry response was lost", request=response.request
                )

        client.event_hooks["response"].append(lose_created)
        try:
            with pytest.raises(httpx.ReadError, match="Retry response was lost"):
                await upload(client, "approved", path=cancelled_retry)
        finally:
            client.event_hooks["response"].remove(lose_created)

    with monkeypatch.context() as patch:
        patch.setattr(preview, "stage_workbook", hold_staging)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            tasks.create_task(retry_with_lost_response())
            await parsing.wait()
            concurrent = await upload(client, "approved", path=cancelled_retry)
            assert concurrent.status_code == 429, concurrent.text
            assert concurrent.json()["error"]["code"] == "import_busy"
            proceed.set()
    retried = await upload(client, "approved", path=cancelled_retry)
    assert retried.status_code == 200, retried.text
    assert retried.json()["batch_id"] == repeated.json()["batch_id"]
    assert retried.json()["attempt_id"] != repeated.json()["attempt_id"]
    assert retried.json()["summary"]["movement_count"] == 7
    history = await client.get(f"{IMPORTS}/batches/{seeded[0].batch}/attempts")
    assert [item["attempt_id"] for item in history.json()["items"]] == [
        retried.json()["attempt_id"],
        repeated.json()["attempt_id"],
    ]
    assert (await upload(client, "approved")).json() == repeated.json()
    expired_retry = expired.headers["location"].removesuffix("/preview") + "/retry"
    restarted = await upload(client, "empty_workbook", path=expired_retry)
    assert restarted.status_code == 201
    assert restarted.json()["batch_id"] == expired.json()["batch_id"]
    assert restarted.json()["attempt_id"] != expired.json()["attempt_id"]
    assert restarted.json()["issue"]["code"] == "empty_workbook"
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
