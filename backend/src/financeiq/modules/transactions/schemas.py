"""HTTP contracts for transaction reads and manual category changes."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from financeiq.api.scalars import CalendarDate, MoneyAmount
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


class TransactionResponse(TransactionCategoryResponse):
    account_id: UUID
    occurred_on: date
    amount: MoneyAmount
    description: str
    kind: TransactionKind


class TransactionListResponse(BaseModel):
    items: list[TransactionResponse]
    next_cursor: str | None
