"""Stateless continuation of the two account history lists."""

import json
from base64 import b64decode, urlsafe_b64encode
from datetime import date
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from financeiq.api.errors import InvalidCursor
from financeiq.modules.accounts.schemas import HistoryDigest


class HistoryListCursor(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: Literal[1] = 1
    scope: str
    day: date
    id: UUID

    @property
    def after(self) -> tuple[date, UUID]:
        return self.day, self.id

    def encode(self) -> str:
        return urlsafe_b64encode(self.model_dump_json().encode("utf-8")).decode("ascii")


class HistoryPreviewCursor(HistoryListCursor):
    facts_version: int = Field(ge=0)
    observed_facts_digest: HistoryDigest


def history_cursor_scope(
    kind: Literal["list", "preview"],
    user_id: UUID,
    account_id: UUID,
    *filters: date,
) -> str:
    fields = [
        kind,
        str(user_id),
        str(account_id),
        *(day.isoformat() for day in filters),
    ]
    return sha256(json.dumps(fields, separators=(",", ":")).encode("utf-8")).hexdigest()


def read_history_cursor[Cursor: HistoryListCursor](
    cursor: str | None, model: type[Cursor], scope: str
) -> Cursor | None:
    if cursor is None:
        return None
    if not 1 <= len(cursor) <= 512:
        raise InvalidCursor
    try:
        decoded = b64decode(cursor, altchars=b"-_", validate=True)
        position = model.model_validate_json(decoded)
    except ValueError, ValidationError:
        raise InvalidCursor from None
    if position.scope != scope or position.encode() != cursor:
        raise InvalidCursor
    return position
