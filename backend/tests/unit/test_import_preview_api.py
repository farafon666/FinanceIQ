from collections.abc import AsyncIterator

import httpx
import pytest

from financeiq.main import create_app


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
