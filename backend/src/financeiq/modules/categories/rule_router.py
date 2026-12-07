"""Protected categorization rule routes for the current owner."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError

from financeiq.api.dependencies import DatabaseSession
from financeiq.api.errors import ErrorResponse, RequestConflict, ValidationErrorResponse
from financeiq.api.json_body import json_request_body, read_json_model
from financeiq.api.origin import SameOriginRoute
from financeiq.modules.auth.dependencies import (
    CSRF_HEADER,
    CurrentSession,
    CurrentWriteSession,
)
from financeiq.modules.categories import rule_service
from financeiq.modules.categories.schemas import (
    RuleCreateRequest,
    RuleListResponse,
    RulePatchRequest,
    RulePrioritiesRequest,
    RuleResponse,
)

CATEGORIZATION_RULES_PREFIX = "/categorization-rules"
router = APIRouter(
    prefix=CATEGORIZATION_RULES_PREFIX,
    tags=["categorization-rules"],
    route_class=SameOriginRoute,
)

_list_errors: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Authentication required"},
    500: {"model": ErrorResponse, "description": "Internal error"},
}
_read_errors = _list_errors | {
    404: {"model": ErrorResponse, "description": "Rule or target category not found"},
    422: {"model": ValidationErrorResponse, "description": "Invalid request fields"},
}
_write_errors = _read_errors | {
    400: {"model": ErrorResponse, "description": "Invalid JSON"},
    403: {"model": ErrorResponse, "description": "Origin or CSRF token rejected"},
    409: {
        "model": ErrorResponse,
        "description": "rule_priority_conflict or rule_category_archived",
    },
    415: {"model": ErrorResponse, "description": "Unsupported media type"},
}
_write_headers = {
    "parameters": [
        {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
        for name in ("Origin", CSRF_HEADER)
    ]
}


@contextmanager
def _rule_error_responses() -> Iterator[None]:
    try:
        yield
    except rule_service.RuleResourceNotFound:
        raise HTTPException(status_code=404) from None
    except rule_service.InvalidRulePattern:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "pattern")}]
        ) from None
    except rule_service.RulePriorityConflict:
        raise RequestConflict(
            "rule_priority_conflict", "Этот приоритет уже занят активным правилом."
        ) from None
    except rule_service.RuleCategoryArchived:
        raise RequestConflict(
            "rule_category_archived",
            "Для активного правила выберите активную категорию.",
        ) from None


@router.get("", responses=_list_errors)
async def read_rules(
    current: CurrentSession, session: DatabaseSession
) -> RuleListResponse:
    rules = await rule_service.list_rules(session, user_id=current.user_id)
    return RuleListResponse.model_validate({"items": rules})


@router.get("/{rule_id}", responses=_read_errors)
async def read_rule(
    rule_id: UUID, current: CurrentSession, session: DatabaseSession
) -> RuleResponse:
    with _rule_error_responses():
        rule = await rule_service.get_rule(
            session, user_id=current.user_id, rule_id=rule_id
        )
    return RuleResponse.model_validate(rule)


@router.post(
    "",
    status_code=201,
    responses=_write_errors
    | {
        201: {
            "description": "Rule created",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri-reference"}}
            },
        }
    },
    openapi_extra=json_request_body(RuleCreateRequest) | _write_headers,
)
async def post_rule(
    request: Request,
    response: Response,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> RuleResponse:
    payload = await read_json_model(request, RuleCreateRequest)
    with _rule_error_responses():
        rule = await rule_service.create_rule(
            session,
            user_id=current.user_id,
            category_id=payload.category_id,
            pattern=payload.pattern,
            priority=payload.priority,
            is_active=payload.is_active,
        )
    response.headers["Location"] = request.app.url_path_for(
        "read_rule", rule_id=rule.id
    )
    return RuleResponse.model_validate(rule)


@router.patch(
    "/priorities",
    responses=_write_errors
    | {
        404: {"model": ErrorResponse, "description": "Rule not found"},
        409: {"model": ErrorResponse, "description": "rule_priority_conflict"},
    },
    openapi_extra=json_request_body(RulePrioritiesRequest) | _write_headers,
)
async def patch_rule_priorities(
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> RuleListResponse:
    payload = await read_json_model(request, RulePrioritiesRequest)
    with _rule_error_responses():
        rules = await rule_service.change_priorities(
            session,
            user_id=current.user_id,
            priorities={item.rule_id: item.priority for item in payload.items},
        )
    return RuleListResponse.model_validate({"items": rules})


@router.patch(
    "/{rule_id}",
    responses=_write_errors,
    openapi_extra=json_request_body(RulePatchRequest) | _write_headers,
)
async def patch_rule(
    rule_id: UUID,
    request: Request,
    current: CurrentWriteSession,
    session: DatabaseSession,
) -> RuleResponse:
    payload = await read_json_model(request, RulePatchRequest)
    with _rule_error_responses():
        rule = await rule_service.edit_rule(
            session,
            user_id=current.user_id,
            rule_id=rule_id,
            **payload.root,
        )
    return RuleResponse.model_validate(rule)
