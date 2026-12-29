from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from financeiq.main import create_app


def test_openapi_documents_retry_and_cancelled_match_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "test")
    monkeypatch.setenv("FINANCEIQ_PUBLIC_ORIGIN", "https://test")
    monkeypatch.setenv(
        "FINANCEIQ_DATABASE_URL",
        "postgresql+asyncpg://synthetic:synthetic@127.0.0.1/financeiq",
    )
    schema = create_app().openapi()
    retry = schema["paths"]["/api/v1/imports/attempts/{attempt_id}/retry"]["post"]
    assert "после отмены" in retry["description"]
    upload = retry["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert upload["required"] == ["file"]
    assert {"200", "201", "404", "409", "429"} <= retry["responses"].keys()
    confirm = schema["paths"]["/api/v1/imports/attempts/{attempt_id}/confirm"]["post"]
    assert {"200", "404", "409", "503"} <= confirm["responses"].keys()
    assert "429" not in confirm["responses"]
    proposal = schema["components"]["schemas"]["MovementProposal"]
    assert proposal["properties"]["financial_review_required"]["type"] == "boolean"
    candidate = schema["components"]["schemas"]["MatchCandidate"]
    assert candidate["properties"]["warning"]["anyOf"] == [
        {"$ref": "#/components/schemas/Diagnostic"},
        {"type": "null"},
    ]


@pytest.mark.asyncio
async def test_import_history_requires_session_and_documents_its_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "test")
    monkeypatch.setenv("FINANCEIQ_PUBLIC_ORIGIN", "https://test")
    monkeypatch.setenv(
        "FINANCEIQ_DATABASE_URL",
        "postgresql+asyncpg://synthetic:synthetic@127.0.0.1/financeiq",
    )
    app = create_app()
    app.state.session_factory = async_sessionmaker()
    routes = {
        "/api/v1/imports": ("ImportBatchPage", False, True),
        "/api/v1/imports/batches/{batch_id}/attempts": (
            "ImportAttemptPage",
            True,
            True,
        ),
        "/api/v1/imports/attempts/{attempt_id}": ("ImportAttemptDetail", True, False),
        "/api/v1/imports/attempts/{attempt_id}/cancellation": (
            "ImportCancellationDetail",
            True,
            False,
        ),
    }
    key = "ac2faa1a-2547-4883-ad35-d4d8c57595cb"
    schema = app.openapi()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        for path, (model, has_resource, paginated) in routes.items():
            response = await client.get(path.format(batch_id=key, attempt_id=key))
            assert response.status_code == 401, path
            assert response.json()["error"]["code"] == "authentication_required"
            assert response.headers["cache-control"] == "no-store"
            operation = schema["paths"][path]["get"]
            query = {
                parameter["name"]: parameter["schema"]
                for parameter in operation.get("parameters", [])
                if parameter["in"] == "query"
            }
            assert set(query) == ({"limit", "cursor"} if paginated else set())
            if paginated:
                assert query["limit"]["minimum"] == 1
                assert query["limit"]["maximum"] == 100
                assert query["limit"]["default"] == 50
            responses = operation["responses"]
            expected = {
                "200": model,
                "401": "ErrorResponse",
                "500": "ErrorResponse",
                "422": "ValidationErrorResponse",
            }
            if has_resource:
                expected["404"] = "ErrorResponse"
            for status, response_model in expected.items():
                assert (
                    responses[status]["content"]["application/json"]["schema"]["$ref"]
                    == f"#/components/schemas/{response_model}"
                )


@pytest.mark.asyncio
async def test_import_upload_checks_origin_before_reading_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "test")
    monkeypatch.setenv("FINANCEIQ_PUBLIC_ORIGIN", "https://test")
    monkeypatch.setenv(
        "FINANCEIQ_DATABASE_URL",
        "postgresql+asyncpg://synthetic:synthetic@127.0.0.1/financeiq",
    )
    app = create_app()

    async def body() -> AsyncIterator[bytes]:
        pytest.fail("The upload body was read before the origin check.")
        yield b""

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.post("/api/v1/imports", content=body())
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_import_decisions_checks_origin_before_reading_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "test")
    monkeypatch.setenv("FINANCEIQ_PUBLIC_ORIGIN", "https://test")
    monkeypatch.setenv(
        "FINANCEIQ_DATABASE_URL",
        "postgresql+asyncpg://synthetic:synthetic@127.0.0.1/financeiq",
    )
    app = create_app()
    path = "/api/v1/imports/attempts/{attempt_id}/preview/decisions"

    async def body() -> AsyncIterator[bytes]:
        pytest.fail("The decisions body was read before the origin check.")
        yield b""

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.patch(
            path.replace("{attempt_id}", "ac2faa1a-2547-4883-ad35-d4d8c57595cb"),
            content=body(),
        )
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    schema = app.openapi()
    operation = schema["paths"][path]["patch"]
    assert {
        parameter["name"]
        for parameter in operation["parameters"]
        if parameter["in"] == "header" and parameter["required"]
    } == {"Origin", "X-CSRF-Token"}
    assert operation["requestBody"]["content"]["application/json"]["schema"][
        "$ref"
    ] == ("#/components/schemas/MatchDecisionsRequest")
    models = schema["components"]["schemas"]
    choices = models["MatchDecisionsRequest"]["properties"]["decisions"]["items"]
    choice_schema = models[choices["$ref"].rsplit("/", 1)[1]]
    assert set(choice_schema["discriminator"]["mapping"]) == {
        "insert",
        "link",
        "pending",
    }


@pytest.mark.asyncio
async def test_import_cancellation_checks_access_and_documents_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "test")
    monkeypatch.setenv("FINANCEIQ_PUBLIC_ORIGIN", "https://test")
    monkeypatch.setenv(
        "FINANCEIQ_DATABASE_URL",
        "postgresql+asyncpg://synthetic:synthetic@127.0.0.1/financeiq",
    )
    app = create_app()
    app.state.session_factory = async_sessionmaker()
    path = "/api/v1/imports/attempts/{attempt_id}/cancellation"
    url = path.format(attempt_id="ac2faa1a-2547-4883-ad35-d4d8c57595cb")

    async def body() -> AsyncIterator[bytes]:
        pytest.fail("The cancellation body was read before the origin check.")
        yield b""

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        preview = await client.get(url + "/preview")
        denied = await client.post(url, content=body())
    assert preview.status_code == 401
    assert denied.status_code == 403
    assert (
        preview.headers["cache-control"]
        == denied.headers["cache-control"]
        == "no-store"
    )
    paths = app.openapi()["paths"]
    assert "409" in paths[path + "/preview"]["get"]["responses"]
    assert (
        paths[path]["post"]["requestBody"]["content"]["application/json"]["schema"][
            "$ref"
        ]
        == "#/components/schemas/ConfirmCancellationRequest"
    )
