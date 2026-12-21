"""Stateless keyset cursors scoped to a private list and its filters."""

import json
from base64 import b64decode, urlsafe_b64encode
from datetime import date
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue

from financeiq.api.errors import InvalidCursor


class ScopedCursor(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: Literal[1] = 1
    scope: str

    def encode(self) -> str:
        return urlsafe_b64encode(self.model_dump_json().encode("utf-8")).decode("ascii")


class ListCursor(ScopedCursor):
    day: date
    id: UUID

    @property
    def after(self) -> tuple[date, UUID]:
        return self.day, self.id


def cursor_scope(*fields: JsonValue) -> str:
    return sha256(json.dumps(fields, separators=(",", ":")).encode("utf-8")).hexdigest()


def read_list_cursor[Cursor: ScopedCursor](
    cursor: str | None, model: type[Cursor], scope: str
) -> Cursor | None:
    if cursor is None:
        return None
    if not 1 <= len(cursor) <= 512:
        raise InvalidCursor
    try:
        decoded = b64decode(cursor, altchars=b"-_", validate=True)
        position = model.model_validate_json(decoded)
    except ValueError:
        raise InvalidCursor from None
    if position.scope != scope or position.encode() != cursor:
        raise InvalidCursor
    return position
