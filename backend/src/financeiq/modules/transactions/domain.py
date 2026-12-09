"""Financial checks applied before inserting an imported fact."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from financeiq.modules.transactions.contracts import (
    InvalidImportedFact,
    NewImportedFact,
)
from financeiq.shared.money import validate_stored_money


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
        if (fact.kind == "income" and amount < 0) or (
            fact.kind == "expense" and amount > 0
        ):
            raise InvalidImportedFact("The amount does not match the confirmed kind.")
        validated.append(replace(fact, amount=amount))
    return tuple(validated)
