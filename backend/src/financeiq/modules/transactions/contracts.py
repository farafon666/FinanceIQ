"""Inputs for imported facts and basic economic classification."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

BasicTransactionKind = Literal["income", "expense", "unclassified"]
type InitialImportKind = BasicTransactionKind


@dataclass(frozen=True)
class NewImportedFact:
    id: UUID
    source_movement_id: UUID
    account_id: UUID
    occurred_on: date
    amount: Decimal
    description: str
    kind: InitialImportKind


@dataclass(frozen=True)
class TransferSide:
    id: UUID
    revision: int


class InvalidImportedFact(ValueError):
    """The proposed fact fails a financial or provenance check."""
