"""HTTP contracts for transaction reads and changes."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from financeiq.api.scalars import CalendarDate, MoneyAmount
from financeiq.modules.transactions.contracts import BasicTransactionKind, TransferSide
from financeiq.shared.financial_evidence import TransactionKind


class TransactionQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    start_date: CalendarDate | None = Field(default=None, description="Inclusive.")
    end_date: CalendarDate | None = Field(default=None, description="Exclusive.")
    account_id: UUID | None = None
    category_id: UUID | None = Field(default=None, description="Effective category.")
    kind: TransactionKind | None = None
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = None

    @field_validator("end_date")
    @classmethod
    def _validate_end_date(
        cls, end_date: date | None, info: ValidationInfo
    ) -> date | None:
        start_date = info.data.get("start_date")
        if end_date is not None and start_date is not None and start_date >= end_date:
            raise ValueError("End date must be after start date.")
        return end_date


class TransactionCategoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    category_id: UUID | None
    expected_revision: int = Field(strict=True, gt=0, le=2**63 - 1)
    request_id: UUID


class TransactionCategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    category_id: UUID | None
    category_origin: Literal["none", "manual", "rule", "inherited"]
    categorization_rule_id: UUID | None
    revision: int


class TransactionKindRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: BasicTransactionKind
    expected_revision: int = Field(strict=True, gt=0, le=2**63 - 1)
    request_id: UUID
    clear_category: bool = Field(
        default=False,
        strict=True,
        description="Explicitly remove the assigned category when moving to unclassified.",
    )

    @field_validator("clear_category")
    @classmethod
    def _validate_clear_category(cls, value: bool, info: ValidationInfo) -> bool:
        if value and "kind" in info.data and info.data["kind"] != "unclassified":
            raise ValueError("Only an unclassified change can clear the category.")
        return value


class TransactionKindResponse(TransactionCategoryResponse):
    kind: BasicTransactionKind


class TransferCounterpartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    transaction_id: UUID
    expected_revision: int = Field(strict=True, gt=0, le=2**63 - 1)


class TransferConfirmationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    request_id: UUID
    expected_revision: int = Field(strict=True, gt=0, le=2**63 - 1)
    own_accounts: Literal[True]
    counterpart: TransferCounterpartRequest | None = None
    clear_categories: bool = Field(
        default=False,
        strict=True,
        description="Explicitly remove the assigned categories on the selected sides.",
    )

    @field_validator("own_accounts", mode="before")
    @classmethod
    def require_consent(cls, value: object) -> Literal[True]:
        if value is not True:
            raise ValueError("Confirm that both accounts belong to you.")
        return value


class TransferConfirmationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    transfer_link_id: UUID
    status: Literal["matched", "unmatched"]
    outgoing: TransferSide | None
    incoming: TransferSide | None


class TransactionResponse(TransactionCategoryResponse):
    account_id: UUID
    occurred_on: date
    amount: MoneyAmount
    description: str
    kind: TransactionKind


class TransactionListResponse(BaseModel):
    items: list[TransactionResponse]
    next_cursor: str | None
