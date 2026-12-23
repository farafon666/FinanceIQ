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
        movements, choices, rules, existing, categories, deadline
    )


def _plan_relationships(
    movements: dict[str, dict[str, JsonValue]],
    choices: dict[str, FinancialDecision],
    rules: tuple[MatchingRule, ...],
    existing: dict[UUID, ImportFactDetails],
    categories: dict[UUID, str],
    deadline: float,
) -> FinancialReview:
    effects: dict[UUID, FinancialEffect] = {}
    transfers: list[tuple[UUID | None, UUID | None]] = []
    originals: dict[UUID, UUID | None] = {}
    claimed: set[UUID] = set()
    refund_choices: list[tuple[UUID, FinancialLine, RefundSelection]] = []
    for key in sorted(choices):
        remaining_preview_time(deadline)
        choice = choices[key]
        identity = choice.movement_id
        line = _resolve(
            movements, existing, MovementReference(movement_id=identity), identity
        )
        _claim(claimed, line, identity)
        selection = choice.selection
        if isinstance(selection, BasicClassification):
            effects[line.id] = _basic_effect(
                line, selection, movements[key], rules, categories, identity
            )
        elif isinstance(selection, TransferClassification):
            other = None
            if selection.counterpart is not None:
                other = _resolve(movements, existing, selection.counterpart, identity)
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
            refund_choices.append((identity, line, selection))

    refund_ids = {line.id for _, line, _ in refund_choices}
    added: dict[UUID, Decimal] = {}
    historical_limits: list[tuple[UUID, FinancialLine, ImportFactDetails]] = []
    for identity, line, selection in refund_choices:
        remaining_preview_time(deadline)
        refund = selection.refund
        _available(
            line,
            identity,
            clear_category=refund.clear_category
            if isinstance(refund, LinkedRefundClassification)
            else True,
        )
        if isinstance(refund, LinkedRefundClassification):
            original = _resolve(movements, existing, refund.original, identity)
            original_effect = effects.get(original.id)
            if original.id in refund_ids or not valid_refund_original(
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
            effects[line.id] = FinancialEffect(
                kind="refund",
                refund_original=original.reference,
                category_origin="inherited",
                category_id=original_effect.category_id
                if original_effect
                else original.category_id,
            )
        else:
            if line.existing and line.kind != "unclassified":
                raise InvalidFinancialDecision(
                    identity,
                    "invalid_unlinked_refund",
                    "Несвязанный возврат требует исходного типа «Не классифицировано».",
                )
            if line.existing and line.existing.last_refund_original_id is not None:
                prior = existing.get(line.existing.last_refund_original_id)
                if prior:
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
    return FinancialReview(effects, tuple(transfers), originals, existing)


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
    review: FinancialReview | None,
) -> None:
    for field in (
        "financial_decisions",
        "financial_review_required",
        "financial_effects",
        "financial_dependencies",
        "financial_sources",
    ):
        plan.pop(field, None)
    if not choices:
        return
    plan["financial_decisions"] = {
        key: value.model_dump(mode="json", exclude_unset=True)
        for key, value in choices.items()
    }
    if review is None:
        plan["financial_review_required"] = True
        return
    movements = cast(dict[str, dict[str, JsonValue]], plan["movements"])
    source_ids = set(choices)
    source_ids.update(
        str(ref.movement_id)
        for choice in choices.values()
        if isinstance(ref := _counterpart(choice), MovementReference)
    )
    plan["financial_sources"] = {
        identity: {
            key: movements[identity].get(key)
            for key in (
                "account_id",
                "occurred_on",
                "amount",
                "decision",
                "selected_fact_id",
                "mixed_transfer_debit",
            )
        }
        for identity in source_ids
    }
    plan["financial_effects"] = {
        key: review.effects[identity].model_dump(mode="json")
        for key, movement in movements.items()
        if (identity := UUID(cast(str, movement.get("selected_fact_id") or key)))
        in review.effects
    }
    plan["financial_dependencies"] = {
        str(identity): {
            "state": fact.state.model_dump(mode="json"),
            "account_id": str(fact.account_id),
            "occurred_on": fact.occurred_on.isoformat(),
            "amount": format_money(fact.amount),
            "refunded_amount": format_money(fact.refunded_amount),
            "last_refund_original_id": str(fact.last_refund_original_id)
            if fact.last_refund_original_id
            else None,
        }
        for identity, fact in review.existing.items()
    }


def same_financial_review(
    previous: dict[str, JsonValue], plan: dict[str, JsonValue]
) -> bool:
    return all(
        previous.get(field) == plan.get(field)
        for field in (
            "financial_effects",
            "financial_dependencies",
            "financial_sources",
        )
    )
