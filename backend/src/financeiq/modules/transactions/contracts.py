"""Inputs for imported facts and basic economic classification."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from financeiq.shared.financial_evidence import TransactionKind

BasicTransactionKind = Literal["income", "expense", "unclassified"]
type InitialImportKind = BasicTransactionKind
type TransferChangeKind = Literal["transfer", "unclassified"]
type TransferChangeConsent = Literal["own_accounts", "clear_categories"]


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


class TransferChangeItem(BaseModel):
    id: UUID
    revision: int
    account_id: UUID
    occurred_on: date
    amount: Decimal
    before_kind: TransactionKind
    after_kind: TransferChangeKind
    before_category_id: UUID | None
    after_category_id: None = None


@dataclass(frozen=True)
class TransferChangedSide(TransferSide):
    kind: TransactionKind


class InvalidImportedFact(ValueError):
    """The proposed fact fails a financial or provenance check."""
