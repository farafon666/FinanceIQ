from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from financeiq.modules.transactions.contracts import (
    InvalidImportedFact,
    NewImportedFact,
)
from financeiq.modules.transactions.domain import validate_imported_facts

NOW = datetime(2026, 12, 9, 20, tzinfo=UTC)
FACT = NewImportedFact(
    id=uuid4(),
    source_movement_id=uuid4(),
    account_id=uuid4(),
    occurred_on=date(2026, 12, 10),
    amount=Decimal("1.23"),
    description="",
    kind="unclassified",
)


@pytest.mark.parametrize("value", ["1.230", "-1.230", "9999999999999999.99"])
def test_accepts_exact_signed_money_in_storage_range(value: str) -> None:
    (fact,) = validate_imported_facts([replace(FACT, amount=Decimal(value))], now=NOW)
    cents = Decimal(value).quantize(Decimal("0.01"))
    assert str(fact.amount) == str(cents)


@pytest.mark.parametrize(
    "value", ["0.00", "-0.00", "1.231", "NaN", "sNaN", "Infinity", "10000000000000000"]
)
def test_rejects_invalid_fact_amounts(value: str) -> None:
    with pytest.raises(InvalidImportedFact):
        validate_imported_facts([replace(FACT, amount=Decimal(value))], now=NOW)


def test_validates_calendar_date_without_shifting_the_fact() -> None:
    before_midnight = datetime(2026, 12, 9, 19, 59, tzinfo=UTC)
    with pytest.raises(InvalidImportedFact):
        validate_imported_facts([FACT], now=before_midnight)
    validate_imported_facts([FACT], now=NOW)


def test_checks_kind_sign_and_comment_length() -> None:
    validate_imported_facts(
        [replace(FACT, kind="income", description="ё" * 2000)], now=NOW
    )
    validate_imported_facts(
        [replace(FACT, kind="expense", amount=Decimal("-1.23"))], now=NOW
    )
    for fact in (
        replace(FACT, kind="income", amount=Decimal("-1.23")),
        replace(FACT, kind="expense"),
        replace(FACT, description="ё" * 2001),
    ):
        with pytest.raises(InvalidImportedFact):
            validate_imported_facts([fact], now=NOW)


def test_rejects_repeated_fact_or_movement_id() -> None:
    for duplicate in (
        replace(FACT, id=uuid4()),
        replace(FACT, source_movement_id=uuid4()),
    ):
        with pytest.raises(InvalidImportedFact):
            validate_imported_facts([FACT, duplicate], now=NOW)
