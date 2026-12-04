"""Protected category routes for the current owner."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import ErrorResponse, ValidationErrorResponse
from financeiq.api.json_body import json_request_body, read_json_model
from financeiq.api.origin import SameOriginRoute
from financeiq.modules.auth.dependencies import (
    CSRF_HEADER,
    CurrentSession,
    CurrentWriteSession,
)
from financeiq.modules.categories import service
from financeiq.modules.categories.schemas import (
    CategoryCreateRequest,
    CategoryListResponse,
    CategoryRenameRequest,
    CategoryResponse,
)

CATEGORIES_PREFIX = "/categories"
router = APIRouter(
    prefix=CATEGORIES_PREFIX, tags=["categories"], route_class=SameOriginRoute
)

_session_errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Authentication required"},
    500: {"model": ErrorResponse, "description": "Internal error"},
}
_not_found = {"model": ErrorResponse, "description": "Category not found"}
_validation_error = {
    "model": ValidationErrorResponse,
    "description": "Invalid request fields",
}
_write_errors = _session_errors | {
    400: {"model": ErrorResponse, "description": "Invalid JSON"},
    403: {"model": ErrorResponse, "description": "Origin or CSRF token rejected"},
    409: {"model": ErrorResponse, "description": "Active category name already in use"},
    415: {"model": ErrorResponse, "description": "Unsupported media type"},
    422: _validation_error,
}
_write_headers = {
    "parameters": [
        {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
        for name in ("Origin", CSRF_HEADER)
    ]
}


@contextmanager
def _write_error_responses() -> Iterator[None]:
    try:
        yield
    except service.InvalidCategoryName:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "name")}]
        ) from None
    except service.CategoryNameConflict:
        raise HTTPException(status_code=409) from None
    except service.CategoryNotFound:
        raise HTTPException(status_code=404) from None


@router.get("", responses=_session_errors)
async def read_categories(
    current: CurrentSession, session: DatabaseSession
) -> CategoryListResponse:
    categories = await service.list_categories(session, user_id=current.user_id)
    return CategoryListResponse(
        items=[CategoryResponse.model_validate(category) for category in categories]
    )


@router.get(
    "/{category_id}",
    responses=_session_errors | {404: _not_found, 422: _validation_error},
)
async def read_category(
    category_id: UUID, current: CurrentSession, session: DatabaseSession
) -> CategoryResponse:
    category = await service.get_category(
        session, user_id=current.user_id, category_id=category_id
    )
    if category is None:
        raise HTTPException(status_code=404)
    return CategoryResponse.model_validate(category)


@router.post(
    "",
    status_code=201,
    responses=_write_errors
    | {
        201: {
            "description": "Category created",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri-reference"}}
            },
        }
    },
    openapi_extra=json_request_body(CategoryCreateRequest) | _write_headers,
)
async def post_category(
    request: Request,
    response: Response,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> CategoryResponse:
    payload = await read_json_model(request, CategoryCreateRequest)
    with _write_error_responses():
        category = await service.create_category(
            session, user_id=current.user_id, kind=payload.kind, name=payload.name
        )
    response.headers["Location"] = request.app.url_path_for(
        "read_category", category_id=category.id
    )
    return CategoryResponse.model_validate(category)


@router.patch(
    "/{category_id}",
    responses=_write_errors | {404: _not_found},
    openapi_extra=json_request_body(CategoryRenameRequest) | _write_headers,
)
async def patch_category(
    category_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> CategoryResponse:
    payload = await read_json_model(request, CategoryRenameRequest)
    with _write_error_responses():
        category = await service.rename_category(
            session, user_id=current.user_id, category_id=category_id, name=payload.name
        )
    return CategoryResponse.model_validate(category)
