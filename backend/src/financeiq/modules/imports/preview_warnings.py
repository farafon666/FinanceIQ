"""Diagnostics derived from the effective classification in a mapped preview."""

from typing import TYPE_CHECKING, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.imports.deadline import remaining_preview_time
from financeiq.modules.imports.preview_schemas import Diagnostic, PreviewSummary
from financeiq.modules.transactions.service import (
    read_import_fact_states,
    read_paired_import_transfer_sides,
)

if TYPE_CHECKING:
    from financeiq.modules.imports.financial_decisions import FinancialReview

CLASSIFICATION_WARNINGS = {
    "unclassified_movement": Diagnostic(
        code="unclassified_movement",
        reason="Экономический смысл движения не установлен. Доходы и расходы неполны, базовый прогноз недоступен.",
        action="Уточните тип движения, если он известен.",
    ),
    "unmatched_transfer": Diagnostic(
        code="unmatched_transfer",
        reason="Для перевода подтверждена только одна сторона. Базовый прогноз недоступен.",
        action="Свяжите стороны, когда в истории будет вторая операция.",
    ),
}


async def update_classification_warnings(
    session: AsyncSession,
    user_id: UUID,
    plan: dict[str, JsonValue],
    summary: PreviewSummary,
    review: FinancialReview,
    warning_rows: set[tuple[str, int]],
    deadline: float,
) -> None:
    movements = cast(dict[str, dict[str, JsonValue]], plan["movements"])
    linked = {
        UUID(cast(str, move["selected_fact_id"]))
        for move in movements.values()
        if move["decision"] == "link"
    }
    new_pairs = {
        side
        for outgoing, incoming in review.transfers
        if outgoing is not None and incoming is not None
        for side in (outgoing, incoming)
    }
    states = await read_import_fact_states(
        session, user_id=user_id, transaction_ids=linked - review.effects.keys()
    )
    existing_pairs = await read_paired_import_transfer_sides(
        session,
        user_id=user_id,
        transaction_ids={
            fact for fact, state in states.items() if state.kind == "transfer"
        },
    )
    codes: set[str] = set()
    for key, move in movements.items():
        remaining_preview_time(deadline)
        move.pop("classification_warning", None)
        coordinate = (cast(str, move["sheet"]), cast(int, move["row"]))
        if move["warnings"]:
            warning_rows.add(coordinate)
        if move["decision"] == "pending":
            continue
        identity = UUID(cast(str, move.get("selected_fact_id") or key))
        effect = review.effects.get(identity)
        kind: JsonValue
        if effect is not None:
            kind = effect.kind
        elif move["decision"] == "link":
            state = states.get(identity)
            kind = state.kind if state else None
        else:
            kind = move["kind"]
        if kind == "unclassified":
            code = "unclassified_movement"
        elif (
            kind == "transfer"
            and identity not in new_pairs
            and identity not in existing_pairs
        ):
            code = "unmatched_transfer"
        else:
            continue
        move["classification_warning"] = code
        warning_rows.add(coordinate)
        codes.add(code)
    summary.warning_row_count = len(warning_rows)
    summary.warnings = [
        warning
        for warning in summary.warnings
        if warning.code not in CLASSIFICATION_WARNINGS
    ] + [CLASSIFICATION_WARNINGS[code] for code in sorted(codes)]
