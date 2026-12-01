"""HTTP contracts for account creation and reads."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator


class AccountCreateRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    name: str = Field(
        description="Account name, 1–100 Unicode code points after trimming whitespace."
    )

    @field_validator("name")
    @classmethod
    def _normalize_name(cls, value: str) -> str:
        name = value.strip()
        if not 1 <= len(name) <= 100 or "\0" in name:
            raise ValueError("Invalid account name.")
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Invalid account name.") from None
        return name


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    currency_code: Literal["RUB"]
    created_at: AwareDatetime
    archived_at: AwareDatetime | None

    @field_validator("created_at", "archived_at")
    @classmethod
    def _normalize_timestamp(cls, value: datetime | None) -> datetime | None:
        return None if value is None else value.astimezone(UTC)


class AccountListResponse(BaseModel):
    items: list[AccountResponse]
