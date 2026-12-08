"""Protected account routes for the current owner."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import ErrorResponse, ValidationErrorResponse
from financeiq.api.json_body import json_request_body, read_json_model
from financeiq.api.origin import SameOriginRoute
from financeiq.api.pagination import ListCursor, read_list_cursor
from financeiq.api.scalars import CalendarDate
from financeiq.modules.accounts import service
from financeiq.modules.accounts.history_cursor import (
    HistoryPreviewCursor,
    history_cursor_scope,
)
from financeiq.modules.accounts.repository import ConfirmedHistory
from financeiq.modules.accounts.schemas import (
    AccountBalanceResponse,
    AccountCreateRequest,
    AccountLifecycleRequest,
    AccountLifecycleResponse,
    AccountListResponse,
    AccountResponse,
    BalanceConfirmationRequest,
    BalanceConfirmationResponse,
    BalanceCorrectionRequest,
    BalanceDate,
    HistoryConfirmationDetail,
    HistoryConfirmationList,
    HistoryConfirmationRequest,
    HistoryConfirmationResponse,
    HistoryFactResponse,
    HistoryPreviewResponse,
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
    "/{account_id}/balance/{balance_date}",
    responses=_session_errors | {404: _not_found, 422: _validation_error},
)
async def read_account_balance(
    account_id: UUID,
    balance_date: BalanceDate,
    current: CurrentSession,
    session: DatabaseSession,
) -> AccountBalanceResponse:
    try:
        result = await service.read_balance(
            session,
            user_id=current.user_id,
            account_id=account_id,
            balance_date=balance_date,
        )
    except service.AccountNotFound:
        raise HTTPException(status_code=404) from None
    except service.InvalidBalanceDate:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("path", "balance_date")}]
        ) from None
    return AccountBalanceResponse.model_validate(
        {
            "account_id": account_id,
            "balance_date": result.balance_date,
            "currency_code": "RUB",
            "status": result.status,
            "balance": result.amount,
            "anchor": result.anchor,
            "reason": result.reason,
            "discrepancy": result.discrepancy,
        }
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


_history_path = "/{account_id}/history-confirmations"
_history_detail_path = _history_path + "/{confirmation_id}"
_history_read_errors = _session_errors | {
    404: {"model": ErrorResponse, "description": "Account or confirmation not found"},
    422: _validation_error,
}
_history_conflict: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorResponse, "description": "Review or command conflicts"},
}
_history_write_errors = _write_errors | _history_read_errors | _history_conflict
_HistoryLimit = Annotated[int, Query(ge=1, le=100)]


@contextmanager
def _history_errors(location: Literal["body", "query"] = "body") -> Iterator[None]:
    try:
        yield
    except service.AccountNotFound, service.HistoryNotFound:
        raise HTTPException(status_code=404) from None
    except service.HistoryConflict:
        raise HTTPException(status_code=409) from None
    except service.InvalidHistoryDate as error:
        raise RequestValidationError(
            [{"type": "value_error", "loc": (location, error.field)}]
        ) from None


def _history_detail(record: ConfirmedHistory) -> HistoryConfirmationDetail:
    reasons: dict[str, Literal["user_revoked", "facts_added", "facts_removed"]] = {
        "revoke_history": "user_revoked",
        "import_confirm": "facts_added",
        "import_cancel": "facts_removed",
    }
    return HistoryConfirmationDetail(
        confirmation_id=record.confirmation_id,
        account_id=record.account_id,
        start_date=record.start_date,
        end_date=record.end_date,
        confirmed_at=record.confirmed_at,
        revoked_at=record.revoked_at,
        revocation_reason=(
            None
            if record.revocation_action_type is None
            else reasons[record.revocation_action_type]
        ),
    )


@router.get(
    _history_path + "/preview", responses=_history_read_errors | _history_conflict
)
async def read_history_preview(
    account_id: UUID,
    start_date: CalendarDate,
    end_date: CalendarDate,
    current: CurrentSession,
    session: DatabaseSession,
    limit: _HistoryLimit = 50,
    cursor: str | None = None,
) -> HistoryPreviewResponse:
    scope = history_cursor_scope(
        "preview", current.user_id, account_id, start_date, end_date
    )
    position = read_list_cursor(cursor, HistoryPreviewCursor, scope)
    with _history_errors("query"):
        preview = await service.review_history(
            session,
            user_id=current.user_id,
            account_id=account_id,
            bounds=service.HistoryRange(start_date, end_date),
            page_size=limit + 1,
            position=(
                None
                if position is None
                else service.HistoryReviewPosition(
                    position.after,
                    position.facts_version,
                    position.observed_facts_digest,
                )
            ),
        )
    items = preview.items[:limit]
    next_cursor = None
    if len(preview.items) > limit:
        last = items[-1]
        next_cursor = HistoryPreviewCursor(
            scope=scope,
            day=last.occurred_on,
            id=last.id,
            facts_version=preview.facts_version,
            observed_facts_digest=preview.facts_digest,
        ).encode()
    return HistoryPreviewResponse(
        items=[HistoryFactResponse.model_validate(fact) for fact in items],
        next_cursor=next_cursor,
        observed_facts_digest=preview.facts_digest,
    )


@router.get(_history_path, responses=_history_read_errors)
async def list_history_confirmations(
    account_id: UUID,
    current: CurrentSession,
    session: DatabaseSession,
    limit: _HistoryLimit = 50,
    cursor: str | None = None,
) -> HistoryConfirmationList:
    scope = history_cursor_scope("list", current.user_id, account_id)
    position = read_list_cursor(cursor, ListCursor, scope)
    with _history_errors():
        records = await service.history_confirmations(
            session,
            user_id=current.user_id,
            account_id=account_id,
            after=None if position is None else position.after,
            limit=limit + 1,
        )
    items = records[:limit]
    next_cursor = None
    if len(records) > limit:
        last = items[-1]
        next_cursor = ListCursor(
            scope=scope, day=last.start_date, id=last.confirmation_id
        ).encode()
    return HistoryConfirmationList(
        items=[_history_detail(record) for record in items], next_cursor=next_cursor
    )


@router.get(_history_detail_path, responses=_history_read_errors)
async def read_history_confirmation(
    account_id: UUID,
    confirmation_id: UUID,
    current: CurrentSession,
    session: DatabaseSession,
) -> HistoryConfirmationDetail:
    with _history_errors():
        record = await service.read_history_confirmation(
            session,
            user_id=current.user_id,
            account_id=account_id,
            confirmation_id=confirmation_id,
        )
    return _history_detail(record)


@router.post(
    _history_path,
    status_code=201,
    responses=_history_write_errors
    | {
        201: {
            "description": "History confirmed",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri-reference"}}
            },
        },
    },
    openapi_extra=json_request_body(HistoryConfirmationRequest) | _write_headers,
)
async def post_history_confirmation(
    account_id: UUID,
    request: Request,
    response: Response,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> HistoryConfirmationResponse:
    payload = await read_json_model(request, HistoryConfirmationRequest)
    with _history_errors():
        record = await service.confirm_history(
            session,
            user_id=current.user_id,
            account_id=account_id,
            request_id=payload.request_id,
            bounds=service.HistoryRange(payload.start_date, payload.end_date),
            observed_facts_digest=payload.observed_facts_digest,
        )
    response.headers["Location"] = request.app.url_path_for(
        "read_history_confirmation",
        account_id=account_id,
        confirmation_id=record.confirmation_id,
    )
    return HistoryConfirmationResponse.model_validate(record)


@router.post(
    _history_detail_path + "/revoke",
    responses=_history_write_errors,
    openapi_extra=_lifecycle_request,
)
async def post_history_revocation(
    account_id: UUID,
    confirmation_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> HistoryConfirmationDetail:
    payload = await read_json_model(request, AccountLifecycleRequest)
    with _history_errors():
        record = await service.revoke_history(
            session,
            user_id=current.user_id,
            account_id=account_id,
            confirmation_id=confirmation_id,
            request_id=payload.request_id,
        )
    return _history_detail(record)
