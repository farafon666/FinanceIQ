"""HTTP contracts for Accounts."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)

from financeiq.shared.money import format_money, parse_stored_money


def _as_utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC)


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


class AccountLifecycleRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    request_id: UUID = Field(
        strict=False, description="Reuse this UUID to retry the same command."
    )


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    currency_code: Literal["RUB"]
    created_at: AwareDatetime
    archived_at: AwareDatetime | None

    _normalize_timestamp = field_validator("created_at", "archived_at")(_as_utc)


class AccountLifecycleResponse(BaseModel):
    account_id: UUID
    archived_at: AwareDatetime | None

    _normalize_timestamp = field_validator("archived_at")(_as_utc)


class AccountListResponse(BaseModel):
    items: list[AccountResponse]


def _parse_balance_date(value: object) -> date:
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
        except ValueError:
            pass
        else:
            if day.isoformat() == value:
                return day
    raise ValueError("Expected a calendar date in YYYY-MM-DD format.")


def _require_eod_consent(value: object) -> Literal[True]:
    if value is not True:
        raise ValueError("The statement balance at end of day must be confirmed.")
    return True


BalanceDate = Annotated[date, BeforeValidator(_parse_balance_date)]


class BalanceConfirmationRequest(AccountLifecycleRequest):
    balance: Annotated[
        Decimal, BeforeValidator(parse_stored_money, json_schema_input_type=str)
    ]
    eod_balance: Annotated[Literal[True], BeforeValidator(_require_eod_consent)]


class BalanceCorrectionRequest(BalanceConfirmationRequest):
    expected_confirmation_id: UUID = Field(strict=False)


class BalanceConfirmationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    confirmation_id: UUID
    account_id: UUID
    balance_date: date
    balance: Decimal
    confirmed_at: AwareDatetime

    @field_validator("confirmed_at")
    @classmethod
    def _normalize_confirmed_at(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @field_serializer("balance")
    def _serialize_balance(self, value: Decimal) -> str:
        return format_money(value)
