"""Stateless continuation of the two account history lists."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import Field

from financeiq.api.pagination import ListCursor, cursor_scope
from financeiq.modules.accounts.schemas import HistoryDigest


class HistoryPreviewCursor(ListCursor):
    facts_version: int = Field(ge=0)
    observed_facts_digest: HistoryDigest


def history_cursor_scope(
    kind: Literal["list", "preview"],
    user_id: UUID,
    account_id: UUID,
    *filters: date,
) -> str:
    return cursor_scope(
        kind,
        str(user_id),
        str(account_id),
        *(day.isoformat() for day in filters),
    )
