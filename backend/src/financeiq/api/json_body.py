"""Strict JSON handling for endpoints that validate access before reading a body."""

import json
from typing import Any, Never

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.requests import ClientDisconnect


async def require_json_content_type(request: Request) -> None:
    content_type = request.headers.get("content-type")
    if content_type is None:
        if await request.body():
            raise HTTPException(status_code=415)
    elif content_type.partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415)


def _reject_json_constant(_: str) -> Never:
    raise ValueError("Invalid JSON constant.")


def decode_json(body: bytes) -> object:
    return json.loads(body, parse_constant=_reject_json_constant)


async def read_json_model[Model: BaseModel](
    request: Request, model: type[Model], *, max_bytes: int | None = None
) -> Model:
    if max_bytes is None:
        await require_json_content_type(request)
    try:
        if max_bytes is None:
            body = await request.body()
        else:
            content_type = request.headers.get("content-type")
            if (
                content_type is not None
                and content_type.partition(";")[0].strip().lower() != "application/json"
            ):
                raise HTTPException(status_code=415)
            buffer = bytearray()
            async for chunk in request.stream():
                if content_type is None and chunk:
                    raise HTTPException(status_code=415)
                if len(buffer) + len(chunk) > max_bytes:
                    raise HTTPException(status_code=413)
                buffer.extend(chunk)
            body = bytes(buffer)
        data = decode_json(body) if body else None
    except ClientDisconnect, RecursionError, ValueError:
        raise HTTPException(status_code=400) from None

    if not body:
        raise RequestValidationError([{"type": "missing", "loc": ("body",)}])
    try:
        return model.model_validate(data)
    except ValidationError as error:
        raise RequestValidationError(
            [
                {"type": issue["type"], "loc": ("body", *issue["loc"])}
                for issue in error.errors(
                    include_url=False, include_context=False, include_input=False
                )
            ]
        ) from None


def json_request_body(model: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": f"#/components/schemas/{model.__name__}"}
                }
            },
        }
    }
