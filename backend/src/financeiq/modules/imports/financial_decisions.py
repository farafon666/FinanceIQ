"""Resolve explicit preview decisions without writing financial facts."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.categories.domain import CategoryKind, MatchingRule
from financeiq.modules.categories.service import active_category_directions
from financeiq.modules.imports.deadline import remaining_preview_time
from financeiq.modules.imports.preview_decisions import suggest_insert_category
from financeiq.modules.imports.preview_repository import PreviewNotFound
from financeiq.modules.imports.preview_schemas import (
    BasicClassification,
    FactReference,
    FinancialDecision,
    FinancialEffect,
    FinancialReference,
    LinkedRefundClassification,
    MatchDecisionIssue,
    MovementReference,
    RefundSelection,
    TransferClassification,
)
from financeiq.modules.transactions.contracts import ImportFactDetails
from financeiq.modules.transactions.domain import (
    matches_kind_sign,
    refund_category_direction,
    valid_refund_original,
    valid_transfer_pair,
)
from financeiq.modules.transactions.service import read_import_fact_details
from financeiq.shared.financial_evidence import TransactionKind
from financeiq.shared.money import format_money


class InvalidFinancialDecision(ValueError):
    def __init__(self, movement_id: UUID, code: str, reason: str) -> None:
        super().__init__("Import financial decision is invalid.")
        self.issue = MatchDecisionIssue(
            movement_id=movement_id,
            code=code,
            reason=reason,
            action="Проверьте финансовое решение для движения.",
        )


@dataclass(frozen=True)
class FinancialLine:
    id: UUID
    reference: FinancialReference
    account_id: UUID
    occurred_on: date
    amount: Decimal
    kind: TransactionKind
    category_id: UUID | None
    mixed: bool
    refunded_amount: Decimal = Decimal()
    existing: ImportFactDetails | None = None


@dataclass(frozen=True)
class FinancialReview:
    effects: dict[UUID, FinancialEffect]
    transfers: tuple[tuple[UUID | None, UUID | None], ...]
    refund_originals: dict[UUID, UUID | None]
    existing: dict[UUID, ImportFactDetails]
    approvals: dict[str, JsonValue]


@dataclass(frozen=True)
class FinancialApprovals:
    previous: dict[str, JsonValue]
    submitted: frozenset[str]

    def accepts(self, key: str, inputs: JsonValue) -> bool:
        return key in self.submitted or self.previous.get(key) == inputs

    def resolve(
        self,
        key: str,
        movements: dict[str, dict[str, JsonValue]],
        existing: dict[UUID, ImportFactDetails],
        choice: FinancialDecision,
    ) -> tuple[FinancialLine, FinancialLine | None] | None:
        if key not in self.submitted and key not in self.previous:
            return None
        identity = choice.movement_id
        try:
            line = _resolve(
                movements, existing, MovementReference(movement_id=identity), identity
            )
            ref = _counterpart(choice)
            other = _resolve(movements, existing, ref, identity) if ref else None
        except InvalidFinancialDecision:
            if key in self.submitted:
                raise
            return None
        return line, other


def saved_financial_decisions(
    plan: dict[str, JsonValue],
) -> dict[str, FinancialDecision]:
    return {
        key: FinancialDecision.model_validate(value)
        for key, value in cast(
            dict[str, JsonValue], plan.get("financial_decisions", {})
        ).items()
    }


def change_financial_decisions(
    plan: dict[str, JsonValue], changes: Sequence[FinancialDecision]
) -> dict[str, FinancialDecision]:
    decisions = saved_financial_decisions(plan)
    movements = cast(dict[str, JsonValue], plan["movements"])
    changed: set[str] = set()
    for choice in changes:
        key = str(choice.movement_id)
        if key not in movements:
            raise PreviewNotFound()
        if key in changed:
            raise InvalidFinancialDecision(
                choice.movement_id,
                "duplicate_movement",
                "Укажите одно финансовое решение для движения.",
            )
        changed.add(key)
        if choice.selection is None:
            decisions.pop(key, None)
        else:
            decisions[key] = choice
    return decisions


def _counterpart(decision: FinancialDecision) -> FinancialReference | None:
    selection = decision.selection
    if isinstance(selection, TransferClassification):
        return selection.counterpart
    if isinstance(selection, RefundSelection) and isinstance(
        selection.refund, LinkedRefundClassification
    ):
        return selection.refund.original
    return None


async def review_financial_decisions(
    session: AsyncSession,
    user_id: UUID,
    plan: dict[str, JsonValue],
    choices: dict[str, FinancialDecision],
    rules: tuple[MatchingRule, ...],
    deadline: float,
    *,
    previous: dict[str, JsonValue],
    submitted: Sequence[FinancialDecision] = (),
) -> FinancialReview:
    movements = cast(dict[str, dict[str, JsonValue]], plan["movements"])
    existing_ids: set[UUID] = set()
    unlinked_ids: set[UUID] = set()
    manual_ids: set[UUID] = set()
    for decision in choices.values():
        remaining_preview_time(deadline)
        selection = decision.selection
        anchor = movements.get(str(decision.movement_id), {}).get("selected_fact_id")
        reference = _counterpart(decision)
        if isinstance(anchor, str):
            existing_ids.add(UUID(anchor))
        if isinstance(reference, FactReference):
            existing_ids.add(reference.fact_id)
        elif isinstance(reference, MovementReference):
            selected = movements.get(str(reference.movement_id), {}).get(
                "selected_fact_id"
            )
            if isinstance(selected, str):
                existing_ids.add(UUID(selected))
        if (
            isinstance(selection, BasicClassification)
            and selection.category_id is not None
        ):
            manual_ids.add(selection.category_id)
        if isinstance(selection, RefundSelection) and not isinstance(
            selection.refund, LinkedRefundClassification
        ):
            if isinstance(anchor, str):
                unlinked_ids.add(UUID(anchor))
            if selection.refund.category_id is not None:
                manual_ids.add(selection.refund.category_id)

    existing = await read_import_fact_details(
        session,
        user_id=user_id,
        transaction_ids=existing_ids,
        unlinked_ids=unlinked_ids,
    )
    categories = await active_category_directions(
        session, user_id=user_id, category_ids=manual_ids
    )
    return _plan_relationships(
        movements,
        choices,
        rules,
        existing,
        categories,
        deadline,
        FinancialApprovals(
            previous=cast(
                dict[str, JsonValue], previous.get("financial_approvals", {})
            ),
            submitted=frozenset(str(item.movement_id) for item in submitted),
        ),
    )


def _fact_evidence(fact: ImportFactDetails) -> dict[str, JsonValue]:
    return {
        "state": fact.state.model_dump(mode="json"),
        "account_id": str(fact.account_id),
        "occurred_on": fact.occurred_on.isoformat(),
        "amount": format_money(fact.amount),
        "refunded_amount": format_money(fact.refunded_amount),
        "last_refund_original_id": str(fact.last_refund_original_id)
        if fact.last_refund_original_id
        else None,
    }


def _line_evidence(line: FinancialLine) -> dict[str, JsonValue]:
    return {
        "id": str(line.id),
        "account_id": str(line.account_id),
        "occurred_on": line.occurred_on.isoformat(),
        "amount": format_money(line.amount),
        "mixed": line.mixed,
        "existing": _fact_evidence(line.existing) if line.existing else None,
    }


def _plan_relationships(
    movements: dict[str, dict[str, JsonValue]],
    choices: dict[str, FinancialDecision],
    rules: tuple[MatchingRule, ...],
    existing: dict[UUID, ImportFactDetails],
    categories: dict[UUID, str],
    deadline: float,
    approvals: FinancialApprovals,
) -> FinancialReview:
    effects: dict[UUID, FinancialEffect] = {}
    transfers: list[tuple[UUID | None, UUID | None]] = []
    originals: dict[UUID, UUID | None] = {}
    claimed: set[UUID] = set()
    approved: dict[str, JsonValue] = {}
    dependencies: dict[UUID, ImportFactDetails] = {}
    refund_choices: list[
        tuple[str, FinancialLine, FinancialLine | None, RefundSelection]
    ] = []

    def approve(key: str, inputs: JsonValue, *facts: ImportFactDetails | None) -> bool:
        if not approvals.accepts(key, inputs):
            return False
        approved[key] = inputs
        dependencies.update((fact.id, fact) for fact in facts if fact is not None)
        return True

    for key in sorted(choices):
        remaining_preview_time(deadline)
        choice = choices[key]
        identity = choice.movement_id
        resolved = approvals.resolve(key, movements, existing, choice)
        if resolved is None:
            continue
        line, other = resolved
        selection = choice.selection
        if isinstance(selection, BasicClassification):
            try:
                effect = _basic_effect(
                    line, selection, movements[key], rules, categories, identity
                )
            except InvalidFinancialDecision:
                if key in approvals.submitted:
                    raise
                continue
            if not approve(
                key,
                {
                    "line": _line_evidence(line),
                    "effect": effect.model_dump(mode="json"),
                },
            ):
                continue
            _claim(claimed, line, identity)
            effects[line.id] = effect
        elif isinstance(selection, TransferClassification):
            if not approve(
                key,
                {
                    "line": _line_evidence(line),
                    "counterpart": _line_evidence(other) if other else None,
                },
                line.existing,
                other.existing if other else None,
            ):
                continue
            _claim(claimed, line, identity)
            if other is not None:
                _claim(claimed, other, identity)
                if not valid_transfer_pair(
                    line.account_id, line.amount, other.account_id, other.amount
                ):
                    raise InvalidFinancialDecision(
                        identity,
                        "invalid_transfer_pair",
                        "Выберите разные счета и равные противоположные суммы.",
                    )
                _available(other, identity, clear_category=selection.clear_categories)
                effects[other.id] = FinancialEffect(
                    kind="transfer", counterpart=line.reference
                )
            _available(line, identity, clear_category=selection.clear_categories)
            effects[line.id] = FinancialEffect(
                kind="transfer", counterpart=other.reference if other else None
            )
            outgoing, incoming = (line, other) if line.amount < 0 else (other, line)
            transfers.append(
                (outgoing.id if outgoing else None, incoming.id if incoming else None)
            )
        elif isinstance(selection, RefundSelection):
            refund_choices.append((key, line, other, selection))

    added: dict[UUID, Decimal] = {}
    historical_limits: list[tuple[UUID, FinancialLine, ImportFactDetails]] = []
    linked_choices: dict[UUID, UUID] = {}
    original_effects = effects.copy()
    for key, line, original, selection in refund_choices:
        remaining_preview_time(deadline)
        identity = UUID(key)
        refund = selection.refund
        if isinstance(refund, LinkedRefundClassification):
            assert original is not None
            original_effect = original_effects.get(original.id)
            category = (
                movements[str(original.id)]["category"]
                if original.existing is None and original_effect is None
                else None
            )
            if not approve(
                key,
                {
                    "line": _line_evidence(line),
                    "original": _line_evidence(original),
                    "original_kind": original_effect.kind
                    if original_effect
                    else original.kind,
                    "original_effect": original_effect.model_dump(mode="json")
                    if original_effect
                    else None,
                    "original_category": category,
                },
                line.existing,
                original.existing,
            ):
                continue
            _claim(claimed, line, identity)
            _available(line, identity, clear_category=refund.clear_category)
            if not valid_refund_original(
                line.amount,
                line.occurred_on,
                original.amount,
                original.occurred_on,
                original_effect.kind if original_effect else original.kind,
            ):
                raise InvalidFinancialDecision(
                    identity,
                    "invalid_refund_original",
                    "Выберите исходный доход или расход с противоположным знаком и подходящей датой.",
                )
            total = added.get(original.id, Decimal()) + abs(line.amount)
            if original.refunded_amount + total > abs(original.amount):
                raise InvalidFinancialDecision(
                    identity,
                    "refund_limit_exceeded",
                    "Возвраты превышают сумму исходной операции.",
                )
            added[original.id] = total
            originals[line.id] = original.id
            linked_choices[line.id] = identity
            effects[line.id] = FinancialEffect(
                kind="refund",
                refund_original=original.reference,
                category_origin="inherited",
                category_id=original_effect.category_id
                if original_effect
                else original.category_id,
            )
        else:
            prior = (
                existing.get(line.existing.last_refund_original_id)
                if line.existing and line.existing.last_refund_original_id
                else None
            )
            if not approve(
                key,
                {
                    "line": _line_evidence(line),
                    "prior_original": _fact_evidence(prior) if prior else None,
                    "category_direction": categories.get(refund.category_id)
                    if refund.category_id
                    else None,
                },
                line.existing,
                prior,
            ):
                continue
            _claim(claimed, line, identity)
            _available(line, identity, clear_category=True)
            if line.existing and line.kind != "unclassified":
                raise InvalidFinancialDecision(
                    identity,
                    "invalid_unlinked_refund",
                    "Несвязанный возврат требует исходного типа «Не классифицировано».",
                )
            if prior is not None:
                historical_limits.append((identity, line, prior))
            _category(
                refund.category_id,
                refund_category_direction(line.amount),
                categories,
                identity,
            )
            originals[line.id] = None
            effects[line.id] = FinancialEffect(
                kind="refund",
                category_id=refund.category_id,
                category_origin="manual",
                refund_warning="unverified_limit",
            )

    for identity, line, prior in historical_limits:
        if prior.refunded_amount + added.get(prior.id, Decimal()) + abs(
            line.amount
        ) > abs(prior.amount):
            raise InvalidFinancialDecision(
                identity,
                "refund_limit_exceeded",
                "Возврат превышает доступную сумму прежнего оригинала.",
            )
    for line_id, identity in linked_choices.items():
        if originals[line_id] in originals:
            raise InvalidFinancialDecision(
                identity,
                "invalid_refund_original",
                "Выберите исходный доход или расход с противоположным знаком и подходящей датой.",
            )
    return FinancialReview(effects, tuple(transfers), originals, dependencies, approved)


def _resolve(
    movements: dict[str, dict[str, JsonValue]],
    existing: dict[UUID, ImportFactDetails],
    reference: FinancialReference,
    identity: UUID,
) -> FinancialLine:
    mixed_source = False
    if isinstance(reference, MovementReference):
        movement = movements.get(str(reference.movement_id))
        if not movement or movement["decision"] == "pending":
            raise InvalidFinancialDecision(
                identity,
                "movement_unavailable",
                "Сначала выберите решение по совпадениям для движения.",
            )
        mixed_source = movement.get("mixed_transfer_debit") is True
        if movement["decision"] == "insert":
            category = cast(dict[str, JsonValue] | None, movement["category"])
            return FinancialLine(
                reference.movement_id,
                reference,
                UUID(cast(str, movement["account_id"])),
                date.fromisoformat(cast(str, movement["occurred_on"])),
                Decimal(cast(str, movement["amount"])),
                cast(TransactionKind, movement["kind"]),
                UUID(cast(str, category["category_id"])) if category else None,
                mixed_source,
            )
        fact_id = UUID(cast(str, movement["selected_fact_id"]))
    else:
        fact_id = reference.fact_id
    fact = existing.get(fact_id)
    if (
        fact is None
        or isinstance(reference, FactReference)
        and fact.state.revision != reference.expected_revision
    ):
        raise InvalidFinancialDecision(
            identity, "fact_unavailable", "Выберите актуальную действующую операцию."
        )
    return FinancialLine(
        fact.id,
        reference,
        fact.account_id,
        fact.occurred_on,
        fact.amount,
        fact.state.kind,
        fact.state.category_id,
        fact.mixed_transfer_debit or mixed_source,
        fact.refunded_amount,
        fact,
    )


def _claim(claimed: set[UUID], line: FinancialLine, identity: UUID) -> None:
    if line.id in claimed:
        raise InvalidFinancialDecision(
            identity,
            "conflicting_financial_decisions",
            "Для одной операции выбраны несовместимые финансовые решения.",
        )
    claimed.add(line.id)


def _available(line: FinancialLine, identity: UUID, *, clear_category: bool) -> None:
    if line.mixed or line.kind in ("transfer", "refund") or line.refunded_amount:
        raise InvalidFinancialDecision(
            identity,
            "invalid_relationship",
            "Операция недоступна для выбранной финансовой связи.",
        )
    if line.existing and line.category_id is not None and not clear_category:
        raise InvalidFinancialDecision(
            identity, "category_clear_required", "Подтвердите снятие прежней категории."
        )


def _category(
    category: UUID | None,
    direction: CategoryKind,
    categories: dict[UUID, str],
    identity: UUID,
) -> None:
    if category is not None and categories.get(category) != direction:
        raise InvalidFinancialDecision(
            identity,
            "invalid_category",
            "Выберите доступную категорию нужного направления.",
        )


def _basic_effect(
    line: FinancialLine,
    selection: BasicClassification,
    movement: dict[str, JsonValue],
    rules: tuple[MatchingRule, ...],
    categories: dict[UUID, str],
    identity: UUID,
) -> FinancialEffect:
    kind = selection.kind
    if (
        line.existing
        or not matches_kind_sign(kind, line.amount)
        or line.mixed
        and kind != "unclassified"
    ):
        raise InvalidFinancialDecision(
            identity, "invalid_kind", "Выберите тип, допустимый для новой операции."
        )
    if kind == "unclassified":
        if selection.category_id is not None:
            raise InvalidFinancialDecision(
                identity,
                "invalid_category",
                "Для операции без экономического типа категория недоступна.",
            )
        return FinancialEffect(kind=kind)
    if "category_id" in selection.model_fields_set:
        _category(selection.category_id, kind, categories, identity)
        return FinancialEffect(
            kind=kind, category_id=selection.category_id, category_origin="manual"
        )
    category = suggest_insert_category(rules, kind, cast(str, movement["comment"]))
    if category is None:
        return FinancialEffect(kind=kind)
    return FinancialEffect(
        kind=kind,
        category_id=category.category_id,
        category_origin="rule",
        categorization_rule_id=category.rule_id,
    )


def publish_financial_review(
    plan: dict[str, JsonValue],
    choices: dict[str, FinancialDecision],
    review: FinancialReview,
) -> None:
    for field in (
        "financial_decisions",
        "financial_review_required",
        "financial_effects",
        "financial_dependencies",
        "financial_approvals",
    ):
        plan.pop(field, None)
    if not choices:
        return
    plan["financial_decisions"] = {
        key: value.model_dump(mode="json", exclude_unset=True)
        for key, value in choices.items()
    }
    movements = cast(dict[str, dict[str, JsonValue]], plan["movements"])
    if awaiting_review := choices.keys() - review.approvals.keys():
        plan["financial_review_required"] = dict.fromkeys(sorted(awaiting_review), True)
    plan["financial_approvals"] = review.approvals
    plan["financial_effects"] = {
        key: review.effects[identity].model_dump(mode="json")
        for key, movement in movements.items()
        if (identity := UUID(cast(str, movement.get("selected_fact_id") or key)))
        in review.effects
    }
    plan["financial_dependencies"] = {
        str(identity): _fact_evidence(fact)
        for identity, fact in review.existing.items()
    }
