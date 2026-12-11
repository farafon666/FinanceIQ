"""Inputs for imported facts and basic economic classification."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from financeiq.shared.financial_evidence import TransactionKind

BasicTransactionKind = Literal["income", "expense", "unclassified"]
type InitialImportKind = BasicTransactionKind
type TransferChangeKind = Literal["transfer", "unclassified"]
type TransferChangeConsent = Literal["own_accounts", "clear_categories"]
type RefundConsent = Literal["clear_category", "unlinked_refund", "unverified_limit"]
type RefundWarning = Literal["unverified_limit"]


class LinkRefund(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    operation: Literal["link"]
    original_transaction_id: UUID


class UnlinkRefund(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    operation: Literal["unlink"]


class ConfirmUnlinkedRefund(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    operation: Literal["confirm_unlinked"]
    category_id: UUID | None


RefundChoice = Annotated[
    LinkRefund | UnlinkRefund | ConfirmUnlinkedRefund, Field(discriminator="operation")
]


class RefundClassification(BaseModel):
    kind: TransactionKind
    refund_of_transaction_id: UUID | None = None
    category_id: UUID | None = None
    category_origin: Literal["none", "manual", "rule", "inherited"] = "none"
    categorization_rule_id: UUID | None = None
    refund_warning: RefundWarning | None = None


class RefundOriginal(BaseModel):
    id: UUID
    revision: int
    account_id: UUID
    occurred_on: date
    amount: Decimal
    available_amount: Decimal


class RefundChangeEffects(BaseModel):
    id: UUID
    revision: int
    account_id: UUID
    occurred_on: date
    amount: Decimal
    before: RefundClassification
    after: RefundClassification
    current_original: RefundOriginal | None
    proposed_original: RefundOriginal | None
    required_consents: list[RefundConsent]


class RefundChangePreview(RefundChangeEffects):
    preview_digest: str


class RefundChangeResult(RefundClassification):
    id: UUID
    revision: int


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
