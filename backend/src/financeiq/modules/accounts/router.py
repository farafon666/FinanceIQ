"""Protected account routes for the current owner."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import ErrorResponse, ValidationErrorResponse
from financeiq.api.json_body import json_request_body, read_json_model
from financeiq.api.origin import SameOriginRoute
from financeiq.modules.accounts import service
from financeiq.modules.accounts.schemas import (
    AccountCreateRequest,
    AccountListResponse,
    AccountResponse,
)
from financeiq.modules.auth.dependencies import (
    CSRF_HEADER,
    CurrentSession,
    CurrentWriteSession,
)

ACCOUNTS_PREFIX = "/accounts"
router = APIRouter(
    prefix=ACCOUNTS_PREFIX, tags=["accounts"], route_class=SameOriginRoute
)

_session_errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Authentication required"},
    500: {"model": ErrorResponse, "description": "Internal error"},
}
_validation_error = {
    "model": ValidationErrorResponse,
    "description": "Invalid request fields",
}


@router.get("", responses=_session_errors)
async def read_accounts(
    current: CurrentSession, session: DatabaseSession
) -> AccountListResponse:
    accounts = await service.list_accounts(session, user_id=current.user_id)
    return AccountListResponse(
        items=[AccountResponse.model_validate(account) for account in accounts]
    )


@router.get(
    "/{account_id}",
    responses=_session_errors
    | {
        404: {"model": ErrorResponse, "description": "Account not found"},
        422: _validation_error,
    },
)
async def read_account(
    account_id: UUID, current: CurrentSession, session: DatabaseSession
) -> AccountResponse:
    account = await service.get_account(
        session, user_id=current.user_id, account_id=account_id
    )
    if account is None:
        raise HTTPException(status_code=404)
    return AccountResponse.model_validate(account)


@router.post(
    "",
    status_code=201,
    responses=_session_errors
    | {
        201: {
            "description": "Account created",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri-reference"}}
            },
        },
        400: {"model": ErrorResponse, "description": "Invalid JSON"},
        403: {"model": ErrorResponse, "description": "Origin or CSRF token rejected"},
        415: {"model": ErrorResponse, "description": "Unsupported media type"},
        422: _validation_error,
    },
    openapi_extra=json_request_body(AccountCreateRequest)
    | {
        "parameters": [
            {
                "name": name,
                "in": "header",
                "required": True,
                "schema": {"type": "string"},
            }
            for name in ("Origin", CSRF_HEADER)
        ]
    },
)
async def post_account(
    request: Request,
    response: Response,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> AccountResponse:
    payload = await read_json_model(request, AccountCreateRequest)
    account = await service.create_account(
        session, user_id=current.user_id, name=payload.name
    )
    response.headers["Location"] = request.app.url_path_for(
        "read_account", account_id=account.id
    )
    return AccountResponse.model_validate(account)
