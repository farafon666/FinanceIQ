"""Shared calendar date input and exact money output for HTTP schemas."""

from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BeforeValidator, PlainSerializer

from financeiq.shared.money import format_money


def _parse_calendar_date(value: object) -> date:
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
        except ValueError:
            pass
        else:
            if day.isoformat() == value:
                return day
    raise ValueError("Expected a calendar date in YYYY-MM-DD format.")


CalendarDate = Annotated[date, BeforeValidator(_parse_calendar_date)]
MoneyAmount = Annotated[Decimal, PlainSerializer(format_money, return_type=str)]
