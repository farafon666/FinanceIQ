"""Inputs for creating actual movements in an import confirmation."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

type InitialImportKind = Literal["income", "expense", "unclassified"]


@dataclass(frozen=True)
class NewImportedFact:
    id: UUID
    source_movement_id: UUID
    account_id: UUID
    occurred_on: date
    amount: Decimal
    description: str
    kind: InitialImportKind


class InvalidImportedFact(ValueError):
    """The proposed fact fails a financial or provenance check."""
