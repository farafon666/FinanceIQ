"""Protected account routes for the current owner."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import ErrorResponse, ValidationErrorResponse
from financeiq.api.json_body import json_request_body, read_json_model
from financeiq.api.origin import SameOriginRoute
from financeiq.modules.accounts import service
from financeiq.modules.accounts.schemas import (
    AccountCreateRequest,
    AccountLifecycleRequest,
    AccountLifecycleResponse,
    AccountListResponse,
    AccountResponse,
    BalanceConfirmationRequest,
    BalanceConfirmationResponse,
    BalanceCorrectionRequest,
    BalanceDate,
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
_not_found = {"model": ErrorResponse, "description": "Account not found"}
_balance_not_found = {
    "model": ErrorResponse,
    "description": "Balance or account not found",
}
_write_errors = _session_errors | {
    400: {"model": ErrorResponse, "description": "Invalid JSON"},
    403: {"model": ErrorResponse, "description": "Origin or CSRF token rejected"},
    415: {"model": ErrorResponse, "description": "Unsupported media type"},
    422: _validation_error,
}
_write_headers = {
    "parameters": [
        {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
        for name in ("Origin", CSRF_HEADER)
    ]
}
_name_request = json_request_body(AccountCreateRequest) | _write_headers
_lifecycle_request = json_request_body(AccountLifecycleRequest) | _write_headers
_lifecycle_errors = _write_errors | {
    404: _not_found,
    409: {
        "model": ErrorResponse,
        "description": "Conflicting request ID or account state",
    },
}
_balance_path = "/{account_id}/balance-confirmations/{balance_date}"
_balance_write_errors = _write_errors | {
    404: _balance_not_found,
    409: {
        "model": ErrorResponse,
        "description": "Conflicting request ID or balance version",
    },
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
    responses=_session_errors | {404: _not_found, 422: _validation_error},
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
    responses=_write_errors
    | {
        201: {
            "description": "Account created",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri-reference"}}
            },
        },
    },
    openapi_extra=_name_request,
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


@router.patch(
    "/{account_id}",
    responses=_write_errors | {404: _not_found},
    openapi_extra=_name_request,
)
async def patch_account_name(
    account_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> AccountResponse:
    payload = await read_json_model(request, AccountCreateRequest)
    try:
        account = await service.rename_account(
            session, user_id=current.user_id, account_id=account_id, name=payload.name
        )
    except service.AccountNotFound:
        raise HTTPException(status_code=404) from None
    return AccountResponse.model_validate(account)


async def _change_account_archive(
    account_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
    *,
    archive: bool,
) -> AccountLifecycleResponse:
    payload = await read_json_model(request, AccountLifecycleRequest)
    try:
        archived_at = await service.change_account_archive(
            session,
            user_id=current.user_id,
            account_id=account_id,
            request_id=payload.request_id,
            archive=archive,
        )
    except service.AccountNotFound:
        raise HTTPException(status_code=404) from None
    except service.AccountLifecycleConflict:
        raise HTTPException(status_code=409) from None
    return AccountLifecycleResponse(account_id=account_id, archived_at=archived_at)


@router.post(
    "/{account_id}/archive",
    responses=_lifecycle_errors,
    openapi_extra=_lifecycle_request,
)
async def post_account_archive(
    account_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> AccountLifecycleResponse:
    return await _change_account_archive(
        account_id, request, current, session, archive=True
    )


@router.post(
    "/{account_id}/restore",
    responses=_lifecycle_errors,
    openapi_extra=_lifecycle_request,
)
async def post_account_restore(
    account_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> AccountLifecycleResponse:
    return await _change_account_archive(
        account_id, request, current, session, archive=False
    )


@router.get(
    _balance_path,
    responses=_session_errors | {404: _balance_not_found, 422: _validation_error},
)
async def read_confirmed_balance(
    account_id: UUID,
    balance_date: BalanceDate,
    current: CurrentSession,
    session: DatabaseSession,
) -> BalanceConfirmationResponse:
    confirmed = await service.get_confirmed_balance(
        session,
        user_id=current.user_id,
        account_id=account_id,
        balance_date=balance_date,
    )
    if confirmed is None:
        raise HTTPException(status_code=404)
    return BalanceConfirmationResponse.model_validate(confirmed)


async def _write_balance_confirmation(
    account_id: UUID,
    balance_date: BalanceDate,
    current: CurrentWriteSession,
    session: DatabaseSession,
    payload: BalanceConfirmationRequest,
    *,
    expected_confirmation_id: UUID | None,
) -> BalanceConfirmationResponse:
    try:
        confirmed = await service.write_balance_confirmation(
            session,
            user_id=current.user_id,
            account_id=account_id,
            balance_date=balance_date,
            request_id=payload.request_id,
            balance=payload.balance,
            expected_confirmation_id=expected_confirmation_id,
        )
    except service.AccountNotFound, service.BalanceNotFound:
        raise HTTPException(status_code=404) from None
    except service.BalanceConflict:
        raise HTTPException(status_code=409) from None
    except service.InvalidBalanceDate:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("path", "balance_date")}]
        ) from None
    return BalanceConfirmationResponse.model_validate(confirmed)


@router.post(
    _balance_path,
    status_code=201,
    responses=_balance_write_errors
    | {
        201: {
            "description": "Balance confirmed",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri-reference"}}
            },
        },
    },
    openapi_extra=json_request_body(BalanceConfirmationRequest) | _write_headers,
)
async def post_balance_confirmation(
    account_id: UUID,
    balance_date: BalanceDate,
    request: Request,
    response: Response,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> BalanceConfirmationResponse:
    payload = await read_json_model(request, BalanceConfirmationRequest)
    confirmed = await _write_balance_confirmation(
        account_id,
        balance_date,
        current,
        session,
        payload,
        expected_confirmation_id=None,
    )
    response.headers["Location"] = request.app.url_path_for(
        "read_confirmed_balance",
        account_id=account_id,
        balance_date=balance_date.isoformat(),
    )
    return confirmed


@router.patch(
    _balance_path,
    responses=_balance_write_errors,
    openapi_extra=json_request_body(BalanceCorrectionRequest) | _write_headers,
)
async def patch_balance_confirmation(
    account_id: UUID,
    balance_date: BalanceDate,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> BalanceConfirmationResponse:
    payload = await read_json_model(request, BalanceCorrectionRequest)
    return await _write_balance_confirmation(
        account_id,
        balance_date,
        current,
        session,
        payload,
        expected_confirmation_id=payload.expected_confirmation_id,
    )
