from time import monotonic
from uuid import UUID, uuid4

from pydantic import JsonValue

from financeiq.modules.imports.financial_decisions import (
    FinancialApprovals,
    FinancialReview,
    _plan_relationships,
)
from financeiq.modules.imports.preview_schemas import FinancialDecision


def test_refund_approval_tracks_the_category_on_its_selected_original() -> None:
    original, refund, unrelated, category = (uuid4() for _ in range(4))
    account = str(uuid4())

    def movement(amount: str, kind: str) -> dict[str, JsonValue]:
        return {
            "decision": "insert",
            "account_id": account,
            "occurred_on": "2026-10-01",
            "amount": amount,
            "category": None,
            "kind": kind,
            "comment": "",
        }

    movements = {
        str(original): movement("-100.00", "expense"),
        str(refund): movement("50.00", "income"),
        str(unrelated): movement("-40.00", "expense"),
    }

    def decision(identity: UUID, selection: dict[str, JsonValue]) -> FinancialDecision:
        return FinancialDecision.model_validate(
            {"movement_id": str(identity), "selection": selection}
        )

    choices = {
        str(refund): decision(
            refund,
            {
                "kind": "refund",
                "refund": {
                    "operation": "link",
                    "original": {"movement_id": str(original)},
                },
            },
        ),
        str(unrelated): decision(unrelated, {"kind": "unclassified"}),
    }

    def review(previous: dict[str, JsonValue], *submitted: str) -> FinancialReview:
        return _plan_relationships(
            movements,
            choices,
            (),
            {},
            {category: "expense"},
            monotonic() + 10,
            FinancialApprovals(previous, frozenset(submitted)),
        )

    first = review({}, *choices)
    assert first.effects[refund].category_id is None
    choices[str(original)] = decision(
        original, {"kind": "expense", "category_id": str(category)}
    )
    changed = review(first.approvals, str(original))
    assert set(changed.effects) == {original, unrelated}
    assert set(changed.approvals) == {str(original), str(unrelated)}
    renewed = review(changed.approvals, str(refund))
    assert renewed.effects[refund].category_id == category
    assert renewed.effects[refund].category_origin == "inherited"
