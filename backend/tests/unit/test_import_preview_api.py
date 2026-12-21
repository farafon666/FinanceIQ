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
