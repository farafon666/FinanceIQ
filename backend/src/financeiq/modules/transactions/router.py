"""Protected transaction routes for the current owner."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import ErrorResponse, ValidationErrorResponse
from financeiq.api.json_body import json_request_body, read_json_model
from financeiq.api.origin import SameOriginRoute
from financeiq.api.pagination import ListCursor, cursor_scope, read_list_cursor
from financeiq.modules.auth.dependencies import (
    CSRF_HEADER,
    CurrentSession,
    CurrentWriteSession,
)
from financeiq.modules.transactions import service
from financeiq.modules.transactions.contracts import (
    RefundChangePreview,
    RefundChangeResult,
    TransferSide,
)
from financeiq.modules.transactions.repository import TransactionFilters
from financeiq.modules.transactions.schemas import (
    RefundChangePreviewRequest,
    RefundChangeRequest,
    TransactionCategoryRequest,
    TransactionCategoryResponse,
    TransactionKindRequest,
    TransactionKindResponse,
    TransactionListResponse,
    TransactionQuery,
    TransactionResponse,
    TransferChangePreviewRequest,
    TransferChangePreviewResponse,
    TransferChangeRequest,
    TransferChangeResponse,
    TransferConfirmationRequest,
    TransferConfirmationResponse,
)

TRANSACTIONS_PREFIX = "/transactions"
router = APIRouter(
    prefix=TRANSACTIONS_PREFIX, tags=["transactions"], route_class=SameOriginRoute
)

_read_errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Authentication required"},
    422: {
        "model": ValidationErrorResponse,
        "description": "Invalid request parameters",
    },
    500: {"model": ErrorResponse, "description": "Internal error"},
}
_not_found = {"model": ErrorResponse, "description": "Resource not found"}
_write_errors = _read_errors | {
    400: {"model": ErrorResponse, "description": "Invalid JSON"},
    403: {"model": ErrorResponse, "description": "Origin or CSRF token rejected"},
    404: _not_found,
    415: {"model": ErrorResponse, "description": "Unsupported media type"},
}
_write_headers = {
    "parameters": [
        {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
        for name in ("Origin", CSRF_HEADER)
    ]
}


@router.get("", responses=_read_errors)
async def read_transactions(
    current: CurrentSession,
    session: DatabaseSession,
    query: Annotated[TransactionQuery, Query()],
) -> TransactionListResponse:
    scope = cursor_scope(
        "transactions",
        str(current.user_id),
        "occurred_on DESC, id DESC",
        query.model_dump(mode="json", exclude={"cursor", "limit"}),
    )
    position = read_list_cursor(query.cursor, ListCursor, scope)
    page = await service.list_transactions(
        session,
        user_id=current.user_id,
        filters=TransactionFilters(
            start_date=query.start_date,
            end_date=query.end_date,
            account_id=query.account_id,
            category_id=query.category_id,
            kind=query.kind,
        ),
        after=None if position is None else position.after,
        limit=query.limit,
    )
    next_cursor = None
    if page.next_position is not None:
        day, identity = page.next_position
        next_cursor = ListCursor(scope=scope, day=day, id=identity).encode()
    return TransactionListResponse(
        items=[TransactionResponse.model_validate(item) for item in page.items],
        next_cursor=next_cursor,
    )


@router.get("/{transaction_id}", responses=_read_errors | {404: _not_found})
async def read_transaction(
    transaction_id: UUID, current: CurrentSession, session: DatabaseSession
) -> TransactionResponse:
    record = await service.get_transaction(
        session, user_id=current.user_id, transaction_id=transaction_id
    )
    if record is None:
        raise HTTPException(status_code=404)
    return TransactionResponse.model_validate(record)


@router.patch(
    "/{transaction_id}/category",
    responses=_write_errors
    | {409: {"model": ErrorResponse, "description": "Category change conflict"}},
    openapi_extra=json_request_body(TransactionCategoryRequest) | _write_headers,
)
async def patch_transaction_category(
    transaction_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> TransactionCategoryResponse:
    payload = await read_json_model(request, TransactionCategoryRequest)
    try:
        result = await service.set_transaction_category(
            session,
            user_id=current.user_id,
            transaction_id=transaction_id,
            category_id=payload.category_id,
            expected_revision=payload.expected_revision,
            request_id=payload.request_id,
        )
    except service.CategoryChangeNotFound:
        raise HTTPException(status_code=404) from None
    except service.CategoryChangeConflict:
        raise HTTPException(status_code=409) from None
    return TransactionCategoryResponse.model_validate(result)


@router.patch(
    "/{transaction_id}/kind",
    responses=_write_errors
    | {
        409: {"model": ErrorResponse, "description": "Economic classification conflict"}
    },
    openapi_extra=json_request_body(TransactionKindRequest) | _write_headers,
)
async def patch_transaction_kind(
    transaction_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> TransactionKindResponse:
    payload = await read_json_model(request, TransactionKindRequest)
    try:
        result = await service.set_transaction_kind(
            session,
            user_id=current.user_id,
            transaction_id=transaction_id,
            kind=payload.kind,
            expected_revision=payload.expected_revision,
            request_id=payload.request_id,
            clear_category=payload.clear_category,
        )
    except service.KindChangeNotFound:
        raise HTTPException(status_code=404) from None
    except service.KindChangeConflict:
        raise HTTPException(status_code=409) from None
    return TransactionKindResponse.model_validate(result)


@router.post(
    "/{transaction_id}/confirm-transfer",
    responses=_write_errors
    | {409: {"model": ErrorResponse, "description": "Transfer confirmation conflict"}},
    openapi_extra=json_request_body(TransferConfirmationRequest) | _write_headers,
)
async def post_transfer_confirmation(
    transaction_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> TransferConfirmationResponse:
    payload = await read_json_model(request, TransferConfirmationRequest)
    counterpart = payload.counterpart
    try:
        result = await service.confirm_transfer(
            session,
            user_id=current.user_id,
            primary=TransferSide(transaction_id, payload.expected_revision),
            request_id=payload.request_id,
            own_accounts=payload.own_accounts,
            counterpart=None
            if counterpart is None
            else TransferSide(
                counterpart.transaction_id, counterpart.expected_revision
            ),
            clear_categories=payload.clear_categories,
        )
    except service.TransferConfirmationNotFound:
        raise HTTPException(status_code=404) from None
    except service.TransferConfirmationConflict:
        raise HTTPException(status_code=409) from None
    return TransferConfirmationResponse.model_validate(result)


_transfer_change_errors = _write_errors | {
    409: {"model": ErrorResponse, "description": "Transfer change conflict"}
}
_transfer_change_path = "/{transaction_id}/transfer-change"


@router.post(
    _transfer_change_path + "/preview",
    responses=_transfer_change_errors,
    openapi_extra=json_request_body(TransferChangePreviewRequest) | _write_headers,
)
async def post_transfer_change_preview(
    transaction_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> TransferChangePreviewResponse:
    payload = (await read_json_model(request, TransferChangePreviewRequest)).root
    try:
        result = await service.preview_transfer_change(
            session,
            user_id=current.user_id,
            transaction_id=transaction_id,
            counterpart_id=payload.counterpart_transaction_id
            if payload.operation == "replace"
            else None,
        )
    except service.TransferConfirmationNotFound:
        raise HTTPException(status_code=404) from None
    except service.TransferConfirmationConflict:
        raise HTTPException(status_code=409) from None
    return TransferChangePreviewResponse.model_validate(result)


@router.post(
    _transfer_change_path,
    responses=_transfer_change_errors,
    openapi_extra=json_request_body(TransferChangeRequest) | _write_headers,
)
async def post_transfer_change(
    transaction_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> TransferChangeResponse:
    payload = (await read_json_model(request, TransferChangeRequest)).root
    try:
        result = await service.change_transfer(
            session,
            user_id=current.user_id,
            transaction_id=transaction_id,
            counterpart_id=payload.counterpart_transaction_id
            if payload.operation == "replace"
            else None,
            request_id=payload.request_id,
            preview_digest=payload.preview_digest,
            own_accounts=payload.own_accounts
            if payload.operation == "replace"
            else False,
            clear_categories=payload.clear_categories
            if payload.operation == "replace"
            else False,
        )
    except service.TransferConfirmationNotFound:
        raise HTTPException(status_code=404) from None
    except service.TransferConfirmationConflict:
        raise HTTPException(status_code=409) from None
    return TransferChangeResponse.model_validate(result)


_refund_change_path = "/{transaction_id}/refund-change"
_refund_change_errors = _write_errors | {
    409: {
        "model": ErrorResponse,
        "description": "Refund decision conflicts with the current state",
    }
}


@router.post(
    _refund_change_path + "/preview",
    responses=_refund_change_errors,
    openapi_extra=json_request_body(RefundChangePreviewRequest) | _write_headers,
)
async def post_refund_change_preview(
    transaction_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> RefundChangePreview:
    payload = (await read_json_model(request, RefundChangePreviewRequest)).root
    try:
        return await service.preview_refund_change(
            session,
            user_id=current.user_id,
            transaction_id=transaction_id,
            choice=payload,
        )
    except service.RefundChangeNotFound:
        raise HTTPException(status_code=404) from None
    except service.RefundChangeConflict:
        raise HTTPException(status_code=409) from None


@router.post(
    _refund_change_path,
    responses=_refund_change_errors,
    openapi_extra=json_request_body(RefundChangeRequest) | _write_headers,
)
async def post_refund_change(
    transaction_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> RefundChangeResult:
    payload = (await read_json_model(request, RefundChangeRequest)).root
    try:
        return await service.change_refund(
            session,
            user_id=current.user_id,
            transaction_id=transaction_id,
            choice=payload,
            request_id=payload.request_id,
            preview_digest=payload.preview_digest,
            accepted_consents=payload.accepted_consents(),
        )
    except service.RefundChangeNotFound:
        raise HTTPException(status_code=404) from None
    except service.RefundChangeConflict:
        raise HTTPException(status_code=409) from None
