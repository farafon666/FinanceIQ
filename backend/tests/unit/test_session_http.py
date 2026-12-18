"""Public contracts for protected routes without a database."""

from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import APIRouter, Request, Response
from fastapi.testclient import TestClient
from httpx import SyncByteStream
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.api.origin import SameOriginRoute
from financeiq.main import create_app
from financeiq.modules.auth import dependencies
from financeiq.modules.auth.dependencies import CurrentWriteSession
from financeiq.modules.auth.domain import encode_token
from financeiq.modules.auth.service import AuthenticatedSession
from financeiq.modules.imports.upload import ImportAdmission, receive_workbook

ME = "/api/v1/auth/me"
LOGOUT = "/api/v1/auth/logout"
ACCOUNTS = "/api/v1/accounts"
ACCOUNT = f"{ACCOUNTS}/{UUID(int=3)}"
BALANCE = f"{ACCOUNT}/balance-confirmations/2026-11-25"
HISTORY = f"{ACCOUNT}/history-confirmations"
TRANSACTIONS = "/api/v1/transactions"
TRANSACTION_CATEGORY = f"{TRANSACTIONS}/{UUID(int=4)}/category"
TRANSACTION_KIND = f"{TRANSACTIONS}/{UUID(int=4)}/kind"
TRANSACTION_TRANSFER = f"{TRANSACTIONS}/{UUID(int=4)}/confirm-transfer"
COOKIE = "__Host-financeiq-session"
ORIGIN = "https://test"
SESSION_TOKEN = encode_token(b"s" * 32)
CSRF_SECRET = b"c" * 32


class UnreadableBody(SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        raise AssertionError("The rejected request body must stay unread.")


@pytest.fixture(autouse=True)
def auth_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "test")
    monkeypatch.setenv("FINANCEIQ_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv(
        "FINANCEIQ_DATABASE_URL",
        "postgresql+asyncpg://test:unused@127.0.0.1:5432/financeiq_test",
    )


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(), base_url=ORIGIN) as test_client:
        yield test_client


@pytest.fixture
def session_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    async def authenticate(
        session: AsyncSession, token: str | None
    ) -> AuthenticatedSession | None:
        if token != SESSION_TOKEN:
            return None
        return AuthenticatedSession(
            id=UUID(int=1),
            user_id=UUID(int=2),
            email="test@example.org",
            timezone="UTC",
            csrf_token_hash=sha256(CSRF_SECRET).digest(),
        )

    monkeypatch.setattr(dependencies, "authenticate_session", authenticate)
    return {"Origin": ORIGIN, "Cookie": f"{COOKIE}={SESSION_TOKEN}"}


@pytest.mark.parametrize("rejection", ["origin", "session", "csrf", None])
def test_workbook_receiver_runs_after_write_guards(
    session_headers: dict[str, str], tmp_path: Path, rejection: str | None
) -> None:
    app = create_app()
    router = APIRouter(route_class=SameOriginRoute)
    admission = ImportAdmission()

    @router.post("/test-workbook")
    async def upload(request: Request, current: CurrentWriteSession) -> Response:
        with admission.reserve(current.user_id):
            async with receive_workbook(
                request.headers.get("content-type"),
                request.stream(),
                temp_root=tmp_path,
            ) as workbook:
                assert workbook.path.read_bytes() == b"synthetic-workbook"
        return Response(status_code=204)

    app.include_router(router)
    multipart = (
        b'--test\r\nContent-Disposition: form-data; name="file"; '
        b'filename="synthetic.xlsx"\r\n\r\nsynthetic-workbook\r\n--test--\r\n'
    )
    headers = session_headers | {
        "X-CSRF-Token": encode_token(CSRF_SECRET),
        "Content-Type": "multipart/form-data; boundary=test",
    }
    if rejection == "origin":
        headers["Origin"] = "https://elsewhere.test"
    if rejection == "session":
        del headers["Cookie"]
    if rejection == "csrf":
        del headers["X-CSRF-Token"]
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.post(
            "/test-workbook",
            headers=headers,
            content=multipart if rejection is None else UnreadableBody(),
        )
    assert (
        response.status_code
        == {"origin": 403, "session": 401, "csrf": 403, None: 204}[rejection]
    )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("method", "path"), [("GET", ME), ("PATCH", ME), ("POST", LOGOUT)]
)
@pytest.mark.parametrize(
    "token", [None, "short", "A" * 42 + "+", "A" * 42 + "B", "A" * 43 + "="]
)
def test_missing_or_noncanonical_cookie_is_unauthenticated(
    client: TestClient, method: str, path: str, token: str | None
) -> None:
    headers = {} if token is None else {"Cookie": f"{COOKIE}={token}"}
    if method != "GET":
        headers["Origin"] = ORIGIN
    payload = {"timezone": "UTC"} if method == "PATCH" else None
    response = client.request(method, path, headers=headers, json=payload)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_required"
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize(
    ("has_session", "status", "code"),
    [
        (False, 401, "authentication_required"),
        (True, 403, "forbidden"),
    ],
)
@pytest.mark.parametrize("unreadable", [False, True])
def test_patch_timezone_checks_session_and_csrf_before_body(
    client: TestClient,
    session_headers: dict[str, str],
    has_session: bool,
    status: int,
    code: str,
    unreadable: bool,
) -> None:
    headers = session_headers if has_session else {"Origin": ORIGIN}
    if not unreadable:
        headers = headers | {"Content-Type": "application/json"}
    request = client.build_request(
        "PATCH",
        ME,
        headers=headers,
        content=UnreadableBody() if unreadable else b"NaN",
    )
    response = client.send(request)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize(
    ("content", "content_type", "status", "code", "field"),
    [
        (b"{ private-json-marker", "application/json", 400, "invalid_json", None),
        (b'"\xff"', "application/json", 400, "invalid_json", None),
        (b"NaN", "application/json", 400, "invalid_json", None),
        (
            b'{"private-json-marker":[Infinity]}',
            "application/json",
            400,
            "invalid_json",
            None,
        ),
        (b'{"timezone":-Infinity}', "application/json", 400, "invalid_json", None),
        (b"NaN", "text/plain", 415, "unsupported_media_type", None),
        (b"{}", None, 415, "unsupported_media_type", None),
        (b"", None, 422, "validation_error", ([], "required")),
        (b"null", "application/json", 422, "validation_error", ([], "invalid_type")),
        (
            b'{"timezone":"NaN"}',
            "application/json",
            422,
            "validation_error",
            (["timezone"], "invalid_value"),
        ),
        (
            b'{"timezone":1e400}',
            "application/json",
            422,
            "validation_error",
            (["timezone"], "invalid_type"),
        ),
        (
            b'{"timezone":"Invalid/private-json-marker"}',
            "application/json",
            422,
            "validation_error",
            (["timezone"], "invalid_value"),
        ),
        (
            b'{"timezone":"UTC","private-json-marker":1}',
            "application/json",
            422,
            "validation_error",
            ([], "unknown_field"),
        ),
    ],
)
def test_patch_timezone_validates_body_after_access_checks(
    client: TestClient,
    session_headers: dict[str, str],
    content: bytes,
    content_type: str | None,
    status: int,
    code: str,
    field: tuple[list[str], str] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    headers = session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)}
    if content_type is not None:
        headers["Content-Type"] = content_type
    with caplog.at_level("DEBUG"):
        response = client.patch(ME, content=content, headers=headers)
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    if status == 400:
        assert set(error) == {"code", "message"}
    if field is not None:
        path, field_code = field
        assert error["fields"] == [
            {"location": "body", "path": path, "code": field_code}
        ]
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert "private-json-marker" not in response.text + caplog.text


def test_profile_method_not_allowed_lists_registered_methods(
    client: TestClient,
) -> None:
    response = client.post(ME)
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, PATCH"
    assert response.json()["error"]["code"] == "method_not_allowed"
    assert response.headers["cache-control"] == "no-store"


def test_openapi_describes_protected_routes(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    me = schema["paths"][ME]["get"]
    change_timezone = schema["paths"][ME]["patch"]
    logout = schema["paths"][LOGOUT]["post"]
    assert me["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/UserProfile"
    }
    assert "requestBody" not in logout
    assert "content" not in logout["responses"]["204"]
    assert "Set-Cookie" in logout["responses"]["204"]["headers"]
    body = change_timezone["requestBody"]
    assert body["required"] is True
    assert body["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/TimezoneUpdateRequest"
    }
    fields = schema["components"]["schemas"]["TimezoneUpdateRequest"]
    assert fields["required"] == ["timezone"]
    assert set(fields["properties"]) == {"timezone"}
    assert fields["properties"]["timezone"]["type"] == "string"
    assert fields["additionalProperties"] is False
    assert set(change_timezone["responses"]) == {
        "200",
        "400",
        "401",
        "403",
        "415",
        "422",
        "500",
    }
    assert (
        change_timezone["responses"]["200"]["content"]
        == me["responses"]["200"]["content"]
    )
    assert change_timezone["responses"]["422"]["content"]["application/json"][
        "schema"
    ] == {"$ref": "#/components/schemas/ValidationErrorResponse"}
    for operation in (change_timezone, logout):
        assert operation["responses"]["403"]["content"]["application/json"][
            "schema"
        ] == {"$ref": "#/components/schemas/ErrorResponse"}
        assert operation["parameters"] == [
            {
                "name": "X-CSRF-Token",
                "in": "header",
                "required": True,
                "schema": {"type": "string"},
            }
        ]
    for operation in (me, change_timezone, logout):
        scheme = next(iter(operation["security"][0]))
        assert schema["components"]["securitySchemes"][scheme] == {
            "type": "apiKey",
            "in": "cookie",
            "name": COOKIE,
        }
        assert set(operation["responses"]) >= {"401", "500"}


def test_production_exposes_protected_session_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINANCEIQ_APP_ENV", "production")
    monkeypatch.setenv("FINANCEIQ_AUTH_RATE_LIMIT_SECRET", "ab" * 32)
    with TestClient(create_app()) as production:
        assert production.post(LOGOUT).status_code == 403
        assert production.patch(ME, json={"timezone": "UTC"}).status_code == 403
        for response in (
            production.get(ME),
            production.patch(ME, headers={"Origin": ORIGIN}, json={"timezone": "UTC"}),
            production.post(LOGOUT, headers={"Origin": ORIGIN}),
        ):
            assert response.status_code == 401
            assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("origin", "has_session", "csrf", "status", "code"),
    [
        (None, False, None, 403, "forbidden"),
        ("https://wrong.test", False, None, 403, "forbidden"),
        (ORIGIN, False, encode_token(CSRF_SECRET), 401, "authentication_required"),
        (ORIGIN, True, None, 403, "forbidden"),
        (ORIGIN, True, "wrong", 403, "forbidden"),
    ],
)
def test_create_account_checks_access_before_reading_body(
    client: TestClient,
    session_headers: dict[str, str],
    origin: str | None,
    has_session: bool,
    csrf: str | None,
    status: int,
    code: str,
) -> None:
    headers = {"Cookie": session_headers["Cookie"]} if has_session else {}
    if origin is not None:
        headers["Origin"] = origin
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    response = client.post(ACCOUNTS, headers=headers, content=UnreadableBody())
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("content", "content_type", "status", "code", "field"),
    [
        (b"{ private-account-marker", "application/json", 400, "invalid_json", None),
        (b'{"name":NaN}', "application/json", 400, "invalid_json", None),
        (b'{"name":"\xff"}', "application/json", 400, "invalid_json", None),
        (b"{}", "text/plain", 415, "unsupported_media_type", None),
        (b"{}", None, 415, "unsupported_media_type", None),
        (b"", None, 422, "validation_error", ([], "required")),
        (b"null", "application/json", 422, "validation_error", ([], "invalid_type")),
        (b"{}", "application/json", 422, "validation_error", (["name"], "required")),
        (
            b'{"name":1}',
            "application/json",
            422,
            "validation_error",
            (["name"], "invalid_type"),
        ),
        (
            b'{"name":null}',
            "application/json",
            422,
            "validation_error",
            (["name"], "invalid_type"),
        ),
        (
            b'{"name":"   "}',
            "application/json",
            422,
            "validation_error",
            (["name"], "invalid_value"),
        ),
        (
            b'{"name":"' + b"x" * 101 + b'"}',
            "application/json",
            422,
            "validation_error",
            (["name"], "invalid_value"),
        ),
        (
            rb'{"name":"private-account-marker\u0000"}',
            "application/json",
            422,
            "validation_error",
            (["name"], "invalid_value"),
        ),
        (
            rb'{"name":"private-account-marker\ud800"}',
            "application/json",
            422,
            "validation_error",
            (["name"], "invalid_value"),
        ),
        (
            b'{"name":"Card","private-account-marker":1}',
            "application/json",
            422,
            "validation_error",
            ([], "unknown_field"),
        ),
    ],
)
@pytest.mark.parametrize(("method", "path"), [("POST", ACCOUNTS), ("PATCH", ACCOUNT)])
def test_account_name_writes_validate_body(
    client: TestClient,
    session_headers: dict[str, str],
    method: str,
    path: str,
    content: bytes,
    content_type: str | None,
    status: int,
    code: str,
    field: tuple[list[str], str] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    headers = session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)}
    if content_type is not None:
        headers["Content-Type"] = content_type
    response = client.request(method, path, headers=headers, content=content)
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    if field is not None:
        field_path, field_code = field
        assert error["fields"] == [
            {"location": "body", "path": field_path, "code": field_code}
        ]
    assert response.headers["cache-control"] == "no-store"
    assert "private-account-marker" not in response.text + caplog.text


def test_accounts_get_requires_session_and_valid_uuid(
    client: TestClient, session_headers: dict[str, str]
) -> None:
    detail = f"{ACCOUNTS}/private-account-marker"
    for path in (ACCOUNTS, detail):
        response = client.get(path)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "authentication_required"
        assert response.headers["cache-control"] == "no-store"

    response = client.get(detail, headers=session_headers)
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"location": "path", "path": ["account_id"], "code": "invalid_type"}
    ]
    assert "private-account-marker" not in response.text

    response = client.delete(ACCOUNTS)
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, POST"
    assert response.headers["cache-control"] == "no-store"


def test_account_changes_validate_account_id(
    client: TestClient, session_headers: dict[str, str]
) -> None:
    detail = f"{ACCOUNTS}/private-account-marker"
    headers = session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)}
    for method, suffix, payload in (
        ("PATCH", "", {"name": "Account"}),
        ("POST", "/archive", {"request_id": str(UUID(int=4))}),
        ("POST", "/restore", {"request_id": str(UUID(int=4))}),
    ):
        response = client.request(
            method, f"{detail}{suffix}", json=payload, headers=headers
        )
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == [
            {"location": "path", "path": ["account_id"], "code": "invalid_type"}
        ]
        assert "private-account-marker" not in response.text


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PATCH", ACCOUNT),
        ("POST", f"{ACCOUNT}/archive"),
        ("POST", f"{ACCOUNT}/restore"),
    ],
)
def test_account_changes_check_access_before_reading_body(
    client: TestClient, session_headers: dict[str, str], method: str, path: str
) -> None:
    for headers, status, code in (
        ({}, 403, "forbidden"),
        ({"Origin": ORIGIN}, 401, "authentication_required"),
        (session_headers, 403, "forbidden"),
    ):
        response = client.request(
            method, path, headers=headers, content=UnreadableBody()
        )
        assert response.status_code == status
        assert response.json()["error"]["code"] == code
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("action", ["archive", "restore"])
@pytest.mark.parametrize(
    ("payload", "path", "code"),
    [
        ({}, ["request_id"], "required"),
        ({"request_id": "private-marker"}, ["request_id"], "invalid_type"),
        ({"request_id": 4}, ["request_id"], "invalid_type"),
        ({"request_id": str(UUID(int=4)), "private-marker": True}, [], "unknown_field"),
    ],
)
def test_account_transition_validates_request_id(
    client: TestClient,
    session_headers: dict[str, str],
    action: str,
    payload: dict[str, object],
    path: list[str],
    code: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    response = client.post(
        f"{ACCOUNT}/{action}",
        json=payload,
        headers=session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)},
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["fields"] == [{"location": "body", "path": path, "code": code}]
    assert response.headers["cache-control"] == "no-store"
    assert "private-marker" not in response.text + caplog.text


def test_openapi_describes_accounts(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    collection = schema["paths"][ACCOUNTS]
    assert set(collection) == {"get", "post"}
    post = collection["post"]
    detail = schema["paths"][f"{ACCOUNTS}/{{account_id}}"]["get"]
    assert set(post["responses"]) == {"201", "400", "401", "403", "415", "422", "500"}
    assert set(collection["get"]["responses"]) == {"200", "401", "500"}
    assert set(detail["responses"]) == {"200", "401", "404", "422", "500"}
    for operation in (collection["get"], post, detail):
        scheme = next(iter(operation["security"][0]))
        assert schema["components"]["securitySchemes"][scheme]["name"] == COOKIE
    assert {
        parameter["name"] for parameter in post["parameters"] if parameter["required"]
    } == {
        "Origin",
        "X-CSRF-Token",
    }
    assert post["requestBody"]["required"] is True
    assert post["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AccountCreateRequest"
    }
    models = schema["components"]["schemas"]
    assert models["AccountCreateRequest"]["required"] == ["name"]
    assert models["AccountCreateRequest"]["additionalProperties"] is False
    assert models["AccountResponse"]["properties"]["currency_code"]["const"] == "RUB"
    assert (
        models["AccountResponse"]["properties"]["created_at"]["format"] == "date-time"
    )
    assert models["AccountListResponse"]["properties"]["items"]["items"] == {
        "$ref": "#/components/schemas/AccountResponse"
    }
    assert "Location" in post["responses"]["201"]["headers"]
    assert post["responses"]["201"]["content"] == detail["responses"]["200"]["content"]
    assert detail["responses"]["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ValidationErrorResponse"
    }

    account_path = f"{ACCOUNTS}/{{account_id}}"
    for operation, request_model, response_model, conflicts in (
        (
            schema["paths"][account_path]["patch"],
            "AccountCreateRequest",
            "AccountResponse",
            set(),
        ),
        *(
            (
                schema["paths"][f"{account_path}/{action}"]["post"],
                "AccountLifecycleRequest",
                "AccountLifecycleResponse",
                {"409"},
            )
            for action in ("archive", "restore")
        ),
    ):
        assert operation["security"] == post["security"]
        assert operation["requestBody"]["required"] is True
        assert operation["requestBody"]["content"]["application/json"]["schema"] == {
            "$ref": f"#/components/schemas/{request_model}"
        }
        assert operation["responses"]["200"]["content"]["application/json"][
            "schema"
        ] == {"$ref": f"#/components/schemas/{response_model}"}
        assert (
            set(operation["responses"])
            == {"200", "400", "401", "403", "404", "415", "422", "500"} | conflicts
        )
        assert {
            field["name"] for field in operation["parameters"] if field["required"]
        } == {"account_id", "Origin", "X-CSRF-Token"}
    assert models["AccountLifecycleRequest"]["required"] == ["request_id"]
    assert models["AccountLifecycleRequest"]["additionalProperties"] is False
    assert (
        models["AccountLifecycleRequest"]["properties"]["request_id"]["format"]
        == "uuid"
    )
    assert set(models["AccountLifecycleResponse"]["required"]) == {
        "account_id",
        "archived_at",
    }


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("stage", ["origin", "session", "csrf"])
def test_balance_write_checks_access_before_body(
    client: TestClient, session_headers: dict[str, str], method: str, stage: str
) -> None:
    headers = {
        "origin": session_headers | {"Origin": "https://elsewhere.test"},
        "session": {"Origin": ORIGIN},
        "csrf": session_headers,
    }[stage]
    response = client.send(
        client.build_request(method, BALANCE, headers=headers, content=UnreadableBody())
    )
    assert response.status_code == (401 if stage == "session" else 403)
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("balance", 1.23),
        ("balance", "1.231"),
        ("balance", "-1.231"),
        ("balance", "10000000000000000.00"),
        ("balance", "-10000000000000000.00"),
        ("balance", "1e0"),
        ("balance", "+1"),
        ("balance", " 1"),
        ("balance", "1,23"),
        ("balance", "１"),
        ("balance", "NaN"),
        ("balance", "Infinity"),
        ("eod_balance", False),
        ("eod_balance", 1),
        ("eod_balance", "true"),
    ],
)
def test_balance_write_rejects_invalid_values(
    client: TestClient, session_headers: dict[str, str], field: str, value: object
) -> None:
    payload: dict[str, object] = {
        "request_id": str(UUID(int=4)),
        "balance": "1.23",
        "eod_balance": True,
    }
    payload[field] = value
    response = client.post(
        BALANCE,
        headers=session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)},
        json=payload,
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert [(item["location"], item["path"]) for item in error["fields"]] == [
        ("body", [field])
    ]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("value", ["2026-02-29", "20261125", "2026-1-25", "0"])
def test_balance_read_rejects_invalid_calendar_date(
    client: TestClient, session_headers: dict[str, str], value: str
) -> None:
    for route in ("balance-confirmations", "balance"):
        response = client.get(f"{ACCOUNT}/{route}/{value}", headers=session_headers)
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == [
            {"location": "path", "path": ["balance_date"], "code": "invalid_value"}
        ]


def test_account_balance_requires_session_and_valid_account_id(
    client: TestClient, session_headers: dict[str, str]
) -> None:
    response = client.get(f"{ACCOUNT}/balance/2026-11-25")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_required"
    assert response.headers["cache-control"] == "no-store"
    response = client.get(
        f"{ACCOUNTS}/invalid/balance/2026-11-25", headers=session_headers
    )
    assert response.status_code == 422
    assert response.json()["error"]["fields"][0]["path"] == ["account_id"]
    assert response.headers["cache-control"] == "no-store"


def test_openapi_describes_account_balance(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    read = schema["paths"][f"{ACCOUNTS}/{{account_id}}/balance/{{balance_date}}"]["get"]
    assert read["security"] == [{"APIKeyCookie": []}]
    assert set(read["responses"]) == {"200", "401", "404", "422", "500"}
    assert {
        parameter["name"]: parameter["schema"]["format"]
        for parameter in read["parameters"]
        if parameter["in"] == "path" and parameter["required"]
    } == {"account_id": "uuid", "balance_date": "date"}
    models = schema["components"]["schemas"]
    properties = models["AccountBalanceResponse"]["properties"]
    assert properties["status"]["$ref"] == "#/components/schemas/BalanceStatus"
    assert set(models["BalanceStatus"]["enum"]) == {"confirmed", "estimated", "unknown"}
    assert properties["reason"]["anyOf"] == [
        {"$ref": "#/components/schemas/BalanceUnavailableReason"},
        {"type": "null"},
    ]
    assert set(models["BalanceUnavailableReason"]["enum"]) == {
        "no_anchor",
        "incomplete_history",
    }
    assert properties["balance"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    discrepancy = models["BalanceDiscrepancyResponse"]["properties"]
    assert discrepancy["estimated_balance"]["type"] == "string"
    assert discrepancy["difference"]["type"] == "string"


def test_balance_correction_requires_the_version_and_explicit_consent(
    client: TestClient, session_headers: dict[str, str]
) -> None:
    response = client.patch(
        BALANCE,
        headers=session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)},
        json={"request_id": str(UUID(int=4)), "balance": "1.23"},
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["fields"] == [
        {"location": "body", "path": [field], "code": "required"}
        for field in ("eod_balance", "expected_confirmation_id")
    ]


def test_openapi_describes_balance_confirmations(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    operations = schema["paths"][
        f"{ACCOUNTS}/{{account_id}}/balance-confirmations/{{balance_date}}"
    ]
    assert set(operations) == {"get", "post", "patch"}
    models = schema["components"]["schemas"]
    read = operations["get"]
    assert set(read["responses"]) == {"200", "401", "404", "422", "500"}
    assert {
        field["name"]: field["schema"]["format"] for field in read["parameters"]
    } == {
        "account_id": "uuid",
        "balance_date": "date",
    }
    assert models["BalanceConfirmationResponse"]["properties"]["balance"]["type"] == (
        "string"
    )
    assert "Location" in operations["post"]["responses"]["201"]["headers"]
    for method, status, model in (
        ("post", "201", "BalanceConfirmationRequest"),
        ("patch", "200", "BalanceCorrectionRequest"),
    ):
        operation = operations[method]
        assert operation["security"] == read["security"]
        assert set(operation["responses"]) == {
            status,
            "400",
            "401",
            "403",
            "404",
            "409",
            "415",
            "422",
            "500",
        }
        assert {field["name"] for field in operation["parameters"]} == {
            "account_id",
            "balance_date",
            "Origin",
            "X-CSRF-Token",
        }
        assert operation["requestBody"]["content"]["application/json"]["schema"] == {
            "$ref": f"#/components/schemas/{model}"
        }
        required = {"request_id", "balance", "eod_balance"}
        if method == "patch":
            required.add("expected_confirmation_id")
        assert set(models[model]["required"]) == required
        assert models[model]["additionalProperties"] is False
        assert models[model]["properties"]["eod_balance"]["const"] is True
        assert models[model]["properties"]["balance"]["type"] == "string"


@pytest.mark.parametrize("suffix", ["", f"/{UUID(int=4)}/revoke"])
@pytest.mark.parametrize("stage", ["origin", "session", "csrf"])
def test_history_write_checks_access_before_body(
    client: TestClient, session_headers: dict[str, str], suffix: str, stage: str
) -> None:
    headers = {
        "origin": session_headers | {"Origin": "https://elsewhere.test"},
        "session": {"Origin": ORIGIN},
        "csrf": session_headers,
    }[stage]
    response = client.send(
        client.build_request(
            "POST", HISTORY + suffix, headers=headers, content=UnreadableBody()
        )
    )
    assert response.status_code == (401 if stage == "session" else 403)
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("start_date", "2020-1-01"),
        ("end_date", "2026-02-29"),
        ("observed_facts_digest", "A" * 64),
        ("observed_facts_digest", "a" * 63),
        ("history_complete", False),
        ("history_complete", 1),
        ("history_complete", "true"),
    ],
)
def test_history_confirmation_rejects_invalid_values(
    client: TestClient, session_headers: dict[str, str], field: str, value: object
) -> None:
    payload: dict[str, object] = {
        "request_id": str(UUID(int=4)),
        "start_date": "2020-01-01",
        "end_date": "2020-01-02",
        "observed_facts_digest": "a" * 64,
        "history_complete": True,
    }
    payload[field] = value
    response = client.post(
        HISTORY,
        headers=session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)},
        json=payload,
    )
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"location": "body", "path": [field], "code": "invalid_value"}
    ]


def test_openapi_describes_history_confirmations(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    base = f"{ACCOUNTS}/{{account_id}}/history-confirmations"
    paths = schema["paths"]
    assert set(paths[base]) == {"get", "post"}
    assert set(paths[base + "/preview"]) == {"get"}
    assert set(paths[base + "/{confirmation_id}"]) == {"get"}
    assert set(paths[base + "/{confirmation_id}/revoke"]) == {"post"}
    preview = paths[base + "/preview"]["get"]
    assert {param["name"] for param in preview["parameters"]} == {
        "account_id",
        "start_date",
        "end_date",
        "limit",
        "cursor",
    }
    create = paths[base]["post"]
    assert "Location" in create["responses"]["201"]["headers"]
    assert {param["name"] for param in create["parameters"]} == {
        "account_id",
        "Origin",
        "X-CSRF-Token",
    }
    model = schema["components"]["schemas"]["HistoryConfirmationRequest"]
    assert model["additionalProperties"] is False
    assert set(model["required"]) == {
        "request_id",
        "start_date",
        "end_date",
        "observed_facts_digest",
        "history_complete",
    }
    assert model["properties"]["history_complete"]["const"] is True
    assert model["properties"]["observed_facts_digest"]["pattern"] == r"^[0-9a-f]{64}$"


def test_openapi_describes_transaction_reads(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    collection = schema["paths"][TRANSACTIONS]
    detail = schema["paths"][f"{TRANSACTIONS}/{{transaction_id}}"]
    assert set(collection) == set(detail) == {"get"}
    listing = collection["get"]
    assert set(listing["responses"]) == {"200", "401", "422", "500"}
    assert set(detail["get"]["responses"]) == {"200", "401", "404", "422", "500"}
    for operation in (listing, detail["get"]):
        scheme = next(iter(operation["security"][0]))
        assert schema["components"]["securitySchemes"][scheme]["name"] == COOKIE
        assert operation["responses"]["422"]["content"]["application/json"][
            "schema"
        ] == {"$ref": "#/components/schemas/ValidationErrorResponse"}

    params = {param["name"]: param for param in listing["parameters"]}
    assert set(params) == {
        "start_date",
        "end_date",
        "account_id",
        "category_id",
        "kind",
        "cursor",
        "limit",
    }
    assert all(not param["required"] for param in params.values())
    assert params["start_date"]["schema"]["anyOf"][0]["format"] == "date"
    assert params["end_date"]["schema"]["anyOf"][0]["format"] == "date"
    assert params["limit"]["schema"]["default"] == 50
    assert params["limit"]["schema"]["minimum"] == 1
    assert params["limit"]["schema"]["maximum"] == 100
    models = schema["components"]["schemas"]
    assert models["TransactionListResponse"]["properties"]["items"]["items"] == {
        "$ref": "#/components/schemas/TransactionResponse"
    }
    fields = models["TransactionResponse"]["properties"]
    assert fields["occurred_on"]["format"] == "date"
    assert fields["amount"]["type"] == "string"


def test_transaction_reads_require_a_session(client: TestClient) -> None:
    for path in (TRANSACTIONS, f"{TRANSACTIONS}/{UUID(int=4)}"):
        response = client.get(path)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "authentication_required"
        assert response.headers["cache-control"] == "no-store"
        response = client.post(path)
        assert response.status_code == 405
        assert response.headers["allow"] == "GET"
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("params", "field", "code"),
    [
        ({"start_date": "2026-02-29"}, ["start_date"], "validation_error"),
        ({"end_date": "2026-10-01T00:00:00Z"}, ["end_date"], "validation_error"),
        (
            {"start_date": "2026-10-02", "end_date": "2026-10-02"},
            ["end_date"],
            "validation_error",
        ),
        (
            {"start_date": "2026-10-02", "end_date": "2026-10-01"},
            ["end_date"],
            "validation_error",
        ),
        ({"account_id": "private-marker"}, ["account_id"], "validation_error"),
        ({"category_id": "private-marker"}, ["category_id"], "validation_error"),
        ({"kind": "private-marker"}, ["kind"], "validation_error"),
        ({"private-marker": "private-marker"}, [], "validation_error"),
        ({"limit": "0"}, ["limit"], "validation_error"),
        ({"limit": "101"}, ["limit"], "validation_error"),
        ({"cursor": ""}, ["cursor"], "invalid_cursor"),
        ({"cursor": "private-marker"}, ["cursor"], "invalid_cursor"),
        ({"cursor": "x" * 513}, ["cursor"], "invalid_cursor"),
    ],
)
def test_transaction_list_validates_query(
    client: TestClient,
    session_headers: dict[str, str],
    params: dict[str, str],
    field: list[str],
    code: str,
) -> None:
    response = client.get(TRANSACTIONS, headers=session_headers, params=params)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == code
    assert len(error["fields"]) == 1
    assert error["fields"][0]["location"] == "query"
    assert error["fields"][0]["path"] == field
    assert response.headers["cache-control"] == "no-store"
    assert "private-marker" not in response.text


def test_transaction_detail_rejects_invalid_id(
    client: TestClient, session_headers: dict[str, str]
) -> None:
    response = client.get(f"{TRANSACTIONS}/private-marker", headers=session_headers)
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == [
        {"location": "path", "path": ["transaction_id"], "code": "invalid_type"}
    ]
    assert response.headers["cache-control"] == "no-store"
    assert "private-marker" not in response.text


def test_openapi_describes_manual_category_write(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    write = schema["paths"][f"{TRANSACTIONS}/{{transaction_id}}/category"]["patch"]
    assert set(write["responses"]) == {
        "200",
        "400",
        "401",
        "403",
        "404",
        "409",
        "415",
        "422",
        "500",
    }
    assert {p["name"] for p in write["parameters"] if p["in"] == "header"} == {
        "Origin",
        "X-CSRF-Token",
    }
    scheme = next(iter(write["security"][0]))
    assert schema["components"]["securitySchemes"][scheme]["name"] == COOKIE
    models = schema["components"]["schemas"]
    body = write["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert set(models[body.rsplit("/", 1)[-1]]["required"]) == {
        "category_id",
        "expected_revision",
        "request_id",
    }
    for model in ("TransactionResponse", "TransactionCategoryResponse"):
        assert {"revision", "category_origin", "categorization_rule_id"} <= set(
            models[model]["properties"]
        )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PATCH", TRANSACTION_CATEGORY),
        ("PATCH", TRANSACTION_KIND),
        ("POST", TRANSACTION_TRANSFER),
    ],
)
@pytest.mark.parametrize(
    ("headers_from_session", "origin", "status"),
    [(True, "https://other.test", 403), (False, ORIGIN, 401), (True, ORIGIN, 403)],
)
def test_transaction_write_checks_access_before_body(
    client: TestClient,
    session_headers: dict[str, str],
    method: str,
    path: str,
    headers_from_session: bool,
    origin: str,
    status: int,
) -> None:
    headers = session_headers if headers_from_session else {}
    request = client.build_request(
        method,
        path,
        headers=headers | {"Origin": origin},
        content=UnreadableBody(),
    )
    response = client.send(request)
    assert response.status_code == status
    assert response.json()["error"]["code"] == (
        "authentication_required" if status == 401 else "forbidden"
    )
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"expected_revision": 1}, ["category_id"]),
        ({"category_id": "private-marker"}, ["category_id"]),
        ({"category_id": None, "expected_revision": 0}, ["expected_revision"]),
        ({"category_id": None, "expected_revision": True}, ["expected_revision"]),
        ({"category_id": None, "expected_revision": "1"}, ["expected_revision"]),
        ({"category_id": None, "expected_revision": 1, "private-marker": 1}, []),
    ],
)
def test_category_write_validates_payload(
    client: TestClient,
    session_headers: dict[str, str],
    payload: dict[str, object],
    field: list[str],
) -> None:
    response = client.patch(
        TRANSACTION_CATEGORY,
        headers=session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)},
        json={"request_id": str(UUID(int=5)), "expected_revision": 1} | payload,
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["fields"][0]["path"] == field
    assert "private-marker" not in response.text


def test_openapi_describes_economic_kind_write(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    patch = schema["paths"][f"{TRANSACTIONS}/{{transaction_id}}/kind"]["patch"]
    assert set(patch["responses"]) == {
        "200",
        "400",
        "401",
        "403",
        "404",
        "409",
        "415",
        "422",
        "500",
    }
    assert {p["name"] for p in patch["parameters"] if p["in"] == "header"} == {
        "Origin",
        "X-CSRF-Token",
    }
    scheme = next(iter(patch["security"][0]))
    assert schema["components"]["securitySchemes"][scheme]["name"] == COOKIE
    models = schema["components"]["schemas"]
    body = patch["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    model = models[body.rsplit("/", 1)[-1]]
    assert set(model["required"]) == {"kind", "expected_revision", "request_id"}
    assert model["properties"]["clear_category"]["default"] is False
    assert set(model["properties"]["kind"]["enum"]) == {
        "income",
        "expense",
        "unclassified",
    }


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"kind": None}, "kind"),
        ({"kind": "transfer"}, "kind"),
        ({"kind": "refund"}, "kind"),
        ({"expected_revision": True}, "expected_revision"),
        ({"expected_revision": 2**63}, "expected_revision"),
        ({"request_id": "invalid"}, "request_id"),
        ({"clear_category": "true"}, "clear_category"),
        ({"kind": "expense", "clear_category": True}, "clear_category"),
    ],
)
def test_kind_write_validates_payload(
    client: TestClient,
    session_headers: dict[str, str],
    payload: dict[str, object],
    field: str,
) -> None:
    response = client.patch(
        TRANSACTION_KIND,
        headers=session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)},
        json={
            "request_id": str(UUID(int=5)),
            "expected_revision": 1,
            "kind": "unclassified",
        }
        | payload,
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["fields"][0]["path"] == [field]


def test_openapi_describes_transfer_confirmation(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    post = schema["paths"][f"{TRANSACTIONS}/{{transaction_id}}/confirm-transfer"][
        "post"
    ]
    assert set(post["responses"]) == {
        "200",
        "400",
        "401",
        "403",
        "404",
        "409",
        "415",
        "422",
        "500",
    }
    assert {p["name"] for p in post["parameters"] if p["in"] == "header"} == {
        "Origin",
        "X-CSRF-Token",
    }
    scheme = next(iter(post["security"][0]))
    assert schema["components"]["securitySchemes"][scheme]["name"] == COOKIE
    models = schema["components"]["schemas"]
    body = post["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    request = models[body.rsplit("/", 1)[-1]]
    assert set(request["required"]) == {
        "own_accounts",
        "expected_revision",
        "request_id",
    }
    assert request["properties"]["own_accounts"]["const"] is True
    assert request["properties"]["clear_categories"]["default"] is False
    response = post["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert set(models[response.rsplit("/", 1)[-1]]["required"]) == {
        "transfer_link_id",
        "status",
        "outgoing",
        "incoming",
    }


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({}, ["own_accounts"]),
        ({"own_accounts": False}, ["own_accounts"]),
        ({"own_accounts": 1}, ["own_accounts"]),
        ({"own_accounts": "true"}, ["own_accounts"]),
        ({"own_accounts": True, "expected_revision": True}, ["expected_revision"]),
        ({"own_accounts": True, "clear_categories": "true"}, ["clear_categories"]),
        (
            {"own_accounts": True, "counterpart": {"transaction_id": "private-marker"}},
            ["counterpart", "transaction_id"],
        ),
        (
            {"own_accounts": True, "counterpart": {"transaction_id": str(UUID(int=5))}},
            ["counterpart", "expected_revision"],
        ),
    ],
)
def test_transfer_confirmation_validates_payload(
    client: TestClient,
    session_headers: dict[str, str],
    payload: dict[str, object],
    field: list[str],
) -> None:
    response = client.post(
        TRANSACTION_TRANSFER,
        headers=session_headers | {"X-CSRF-Token": encode_token(CSRF_SECRET)},
        json={"request_id": str(UUID(int=5)), "expected_revision": 1} | payload,
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["fields"][0]["path"] == field
    assert "private-marker" not in response.text
