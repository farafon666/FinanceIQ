"""Apply explicit match decisions to the temporary import plan."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import cast
from uuid import UUID

from pydantic import JsonValue

from financeiq.modules.categories.domain import MatchingRule, find_first_match
from financeiq.modules.imports.deadline import remaining_preview_time
from financeiq.modules.imports.matching_repository import MovementKey
from financeiq.modules.imports.preview_repository import PreviewNotFound
from financeiq.modules.imports.preview_schemas import (
    CategoryProposal,
    InsertChoice,
    LinkChoice,
    MatchChoice,
    MatchDecisionIssue,
    PreviewSummary,
)
from financeiq.shared.financial_evidence import TransactionKind


class InvalidMatchDecision(ValueError):
    def __init__(self, movement_id: UUID, code: str, reason: str) -> None:
        super().__init__("Import match decision is invalid.")
        self.issue = MatchDecisionIssue(
            movement_id=movement_id,
            code=code,
            reason=reason,
            action="Проверьте совпадения и выберите действие для движения.",
        )


def suggest_insert_category(
    rules: tuple[MatchingRule, ...], kind: TransactionKind, comment: str
) -> CategoryProposal | None:
    rule = find_first_match(rules, kind=kind, description=comment)
    return (
        CategoryProposal(category_id=rule.category_id, rule_id=rule.rule_id)
        if rule
        else None
    )


def _movements(plan: dict[str, JsonValue]) -> dict[str, dict[str, JsonValue]]:
    return cast(dict[str, dict[str, JsonValue]], plan.get("movements", {}))


def saved_match_choices(plan: dict[str, JsonValue]) -> list[MatchChoice]:
    choices: list[MatchChoice] = []
    for identity, movement in _movements(plan).items():
        if movement["decision"] == "link":
            choices.append(
                LinkChoice.model_validate(
                    {
                        "movement_id": identity,
                        "decision": "link",
                        "fact_id": movement.get("selected_fact_id"),
                    }
                )
            )
        elif (
            movement["decision"] == "insert" and movement["match_group_id"] is not None
        ):
            choices.append(InsertChoice(movement_id=UUID(identity), decision="insert"))
    return choices


def refresh_insert_categories(
    plan: dict[str, JsonValue], rules: tuple[MatchingRule, ...], deadline: float
) -> None:
    for movement in _movements(plan).values():
        remaining_preview_time(deadline)
        if movement["decision"] == "insert":
            category = suggest_insert_category(
                rules,
                cast("TransactionKind", movement["kind"]),
                cast(str, movement["comment"]),
            )
            movement["category"] = (
                category.model_dump(mode="json") if category else None
            )


def _apply_decision(
    movement: dict[str, JsonValue],
    decision: str,
    selected_fact_id: str | None,
    rules: tuple[MatchingRule, ...],
) -> None:
    if (
        movement["decision"] == decision
        and movement.get("selected_fact_id") == selected_fact_id
    ):
        return
    movement["decision"] = decision
    if selected_fact_id is None:
        movement.pop("selected_fact_id", None)
    else:
        movement["selected_fact_id"] = selected_fact_id
    category = (
        suggest_insert_category(
            rules,
            cast("TransactionKind", movement["kind"]),
            cast(str, movement["comment"]),
        )
        if decision == "insert"
        else None
    )
    movement["category"] = category.model_dump(mode="json") if category else None


def apply_match_decisions(
    plan: dict[str, JsonValue],
    choices: Sequence[MatchChoice],
    rules: tuple[MatchingRule, ...],
    deadline: float,
) -> dict[UUID, tuple[MovementKey, int]]:
    movements = _movements(plan)
    groups = cast(dict[str, dict[str, JsonValue]], plan["groups"])
    active_candidates: dict[str, dict[str, int]] = {}
    requested: set[str] = set()
    selected_links: dict[UUID, tuple[MovementKey, int]] = {}
    for choice in choices:
        remaining_preview_time(deadline)
        movement_id = str(choice.movement_id)
        movement = movements.get(movement_id)
        if movement is None:
            raise PreviewNotFound()
        if movement_id in requested:
            raise InvalidMatchDecision(
                choice.movement_id,
                "duplicate_movement",
                "Укажите одно решение для движения.",
            )
        requested.add(movement_id)
        group_id = movement["match_group_id"]
        if group_id is None:
            raise InvalidMatchDecision(
                choice.movement_id,
                "match_not_required",
                "Для этого движения нет неоднозначных совпадений.",
            )
        fact_id = None
        if isinstance(choice, LinkChoice):
            group = str(group_id)
            if group not in active_candidates:
                active_candidates[group] = {
                    cast(str, item["fact_id"]): cast(int, item["revision"])
                    for item in cast(
                        list[dict[str, JsonValue]], groups[group]["candidates"]
                    )
                    if item["cancellation_id"] is None
                }
            fact_id = str(choice.fact_id)
            revision = active_candidates[group].get(fact_id)
            if revision is None:
                raise InvalidMatchDecision(
                    choice.movement_id,
                    "invalid_candidate",
                    "Выберите действующего кандидата из группы совпадений.",
                )
            key = MovementKey(
                UUID(cast(str, movement["account_id"])),
                date.fromisoformat(cast(str, movement["occurred_on"])),
                Decimal(cast(str, movement["amount"])),
            )
            selected_links[choice.fact_id] = (key, revision)
        _apply_decision(movement, choice.decision, fact_id, rules)

    linked: dict[str, str] = {}
    for movement_id, movement in movements.items():
        remaining_preview_time(deadline)
        if movement["decision"] == "link":
            fact_id = cast(str, movement["selected_fact_id"])
            if fact_id in linked:
                repeated = movement_id if movement_id in requested else linked[fact_id]
                raise InvalidMatchDecision(
                    UUID(repeated),
                    "duplicate_link",
                    "Этот факт уже выбран для другого движения книги.",
                )
            linked[fact_id] = movement_id
    return selected_links


def _group_members(movements: dict[str, dict[str, JsonValue]]) -> dict[str, set[str]]:
    members: dict[str, set[str]] = defaultdict(set)
    for identity, movement in movements.items():
        if (group := movement["match_group_id"]) is not None:
            members[str(group)].add(identity)
    return members


def retain_match_decisions(
    previous: dict[str, JsonValue],
    plan: dict[str, JsonValue],
    rules: tuple[MatchingRule, ...],
    deadline: float,
) -> None:
    old_movements = _movements(previous)
    resolved = {
        identity: movement
        for identity, movement in old_movements.items()
        if movement["match_group_id"] is not None and movement["decision"] != "pending"
    }
    if not resolved:
        return
    movements = _movements(plan)
    old_members, members = _group_members(old_movements), _group_members(movements)
    old_groups = cast(dict[str, JsonValue], previous["groups"])
    groups = cast(dict[str, JsonValue], plan["groups"])
    unchanged: dict[str, bool] = {}
    for identity, old in resolved.items():
        remaining_preview_time(deadline)
        movement = movements.get(identity)
        if movement is None:
            continue
        old_group, group = str(old["match_group_id"]), str(movement["match_group_id"])
        if old_group not in unchanged:
            unchanged[old_group] = (
                movement["match_group_id"] is not None
                and old_members[old_group] == members[group]
                and all(
                    old[key] == movement[key]
                    for key in ("account_id", "occurred_on", "amount")
                )
                and old_groups[old_group] == groups[group]
            )
        if unchanged[old_group]:
            _apply_decision(
                movement,
                cast(str, old["decision"]),
                cast(str | None, old.get("selected_fact_id")),
                rules,
            )


def summarize_match_decisions(
    plan: dict[str, JsonValue], summary: PreviewSummary
) -> None:
    movements = _movements(plan).values()
    summary.proposed_insert_count = sum(
        movement["decision"] == "insert" for movement in movements
    )
    summary.pending_count = sum(
        movement["decision"] == "pending" for movement in movements
    )
    summary.required_actions = ["confirm_source"]
    if summary.pending_count:
        summary.required_actions.append("resolve_matches")
    if plan.get("financial_review_required"):
        summary.required_actions.append("review_financial_decisions")
    plan["summary"] = summary.model_dump(mode="json")
