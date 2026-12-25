"""Inputs for imported facts and basic economic classification."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from financeiq.shared.financial_evidence import TransactionKind, TransactionState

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
    category_id: UUID | None = None
    category_origin: Literal["none", "manual", "rule"] = "none"
    categorization_rule_id: UUID | None = None
    final_kind: Literal["transfer", "refund"] | None = None
    refund_of_transaction_id: UUID | None = None


@dataclass(frozen=True)
class ImportFactDetails:
    id: UUID
    account_id: UUID
    occurred_on: date
    amount: Decimal
    state: TransactionState
    mixed_transfer_debit: bool
    refunded_amount: Decimal
    last_refund_original_id: UUID | None


@dataclass(frozen=True)
class ImportedTransfer:
    id: UUID
    outgoing_transaction_id: UUID | None
    incoming_transaction_id: UUID | None


@dataclass(frozen=True)
class CancellationRelationship:
    kind: Literal["transfer", "refund"]
    id: UUID
    from_transaction_id: UUID | None
    to_transaction_id: UUID | None

    def transaction_ids(self) -> set[UUID]:
        return {
            identity
            for identity in (self.from_transaction_id, self.to_transaction_id)
            if identity is not None
        }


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
