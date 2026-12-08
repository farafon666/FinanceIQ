"""Protected read routes for the current owner's transactions."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import ErrorResponse, ValidationErrorResponse
from financeiq.api.pagination import ListCursor, cursor_scope, read_list_cursor
from financeiq.modules.auth.dependencies import CurrentSession
from financeiq.modules.transactions import service
from financeiq.modules.transactions.repository import TransactionFilters
from financeiq.modules.transactions.schemas import (
    TransactionListResponse,
    TransactionQuery,
    TransactionResponse,
)

TRANSACTIONS_PREFIX = "/transactions"
router = APIRouter(prefix=TRANSACTIONS_PREFIX, tags=["transactions"])

_read_errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Authentication required"},
    422: {
        "model": ValidationErrorResponse,
        "description": "Invalid request parameters",
    },
    500: {"model": ErrorResponse, "description": "Internal error"},
}
_not_found = {"model": ErrorResponse, "description": "Transaction not found"}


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
