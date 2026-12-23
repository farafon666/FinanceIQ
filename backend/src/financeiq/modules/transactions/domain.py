"""Financial checks for imported facts and manual decisions."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from financeiq.modules.categories.domain import CategoryKind
from financeiq.modules.transactions.contracts import (
    BasicTransactionKind,
    InvalidImportedFact,
    NewImportedFact,
)
from financeiq.shared.money import validate_stored_money


def matches_kind_sign(kind: BasicTransactionKind, amount: Decimal) -> bool:
    match kind:
        case "income":
            return amount > 0
        case "expense":
            return amount < 0
        case "unclassified":
            return not amount.is_zero()


def manual_category_direction(
    kind: str, *, amount: Decimal, linked_refund: bool
) -> CategoryKind | None:
    if kind == "income":
        return "income"
    if kind == "expense":
        return "expense"
    if kind == "refund" and not linked_refund:
        return refund_category_direction(amount)
    return None


def refund_category_direction(amount: Decimal) -> CategoryKind:
    return "expense" if amount > 0 else "income"


def valid_transfer_pair(
    first_account: UUID,
    first_amount: Decimal,
    second_account: UUID,
    second_amount: Decimal,
) -> bool:
    return first_account != second_account and first_amount == -second_amount


def valid_refund_original(
    amount: Decimal,
    occurred_on: date,
    original_amount: Decimal,
    original_day: date,
    original_kind: str,
) -> bool:
    return (
        original_kind in ("income", "expense")
        and (amount > 0) != (original_amount > 0)
        and occurred_on >= original_day
    )


def validate_imported_facts(
    facts: Sequence[NewImportedFact], *, now: datetime
) -> tuple[NewImportedFact, ...]:
    if len({fact.id for fact in facts}) != len(facts) or len(
        {fact.source_movement_id for fact in facts}
    ) != len(facts):
        raise InvalidImportedFact("An import must use distinct fact and movement IDs.")

    today = now.astimezone(ZoneInfo("Europe/Saratov")).date()
    validated = []
    for fact in facts:
        try:
            amount = validate_stored_money(fact.amount)
        except ValueError:
            raise InvalidImportedFact("Invalid imported amount.") from None
        if amount.is_zero():
            raise InvalidImportedFact("An imported fact must have a nonzero amount.")
        if type(fact.occurred_on) is not date or fact.occurred_on > today:
            raise InvalidImportedFact("Invalid imported date.")
        if len(fact.description) > 2000:
            raise InvalidImportedFact("The imported comment exceeds the storage limit.")
        if fact.kind not in ("income", "expense", "unclassified"):
            raise InvalidImportedFact("Invalid initial kind for an imported fact.")
        if not matches_kind_sign(fact.kind, amount):
            raise InvalidImportedFact("The amount does not match the confirmed kind.")
        if fact.final_kind is not None and fact.kind != "unclassified":
            raise InvalidImportedFact(
                "A financial relationship requires its own import classification."
            )
        validated.append(replace(fact, amount=amount))
    return tuple(validated)
