"""Diagnostics derived from the effective movements and accounts in a mapped preview."""

from typing import TYPE_CHECKING, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.accounts.service import read_account_confirmation_statuses
from financeiq.modules.imports.deadline import remaining_preview_time
from financeiq.modules.imports.preview_schemas import Diagnostic, PreviewSummary
from financeiq.modules.transactions.service import (
    read_import_fact_states,
    read_paired_import_transfer_sides,
)

if TYPE_CHECKING:
    from financeiq.modules.imports.financial_decisions import FinancialReview

CLASSIFICATION_WARNINGS = {
    "missing_category": Diagnostic(
        code="missing_category",
        reason="У движения нет категории FinanceIQ. В разбивке по категориям оно попадёт в группу «Без категории».",
        action="Назначьте категорию, если она известна.",
    ),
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
_MISSING_BALANCE = Diagnostic(
    code="missing_confirmed_balance",
    reason="У счёта нет подтверждённого остатка. Без опоры остаток неизвестен.",
    action="Подтвердите остаток по выписке отдельно от импорта.",
)
_MISSING_HISTORY = Diagnostic(
    code="missing_history_confirmation",
    reason="У счёта нет действующего подтверждения полноты истории. Для расчёта остатка от опоры и прогноза нужна подтверждённая история.",
    action="Сверьте историю счёта с выпиской и подтвердите полноту за нужный период.",
)


async def update_preview_warnings(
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
    original_ids = {
        state.refund_of_transaction_id
        for state in states.values()
        if state.refund_of_transaction_id is not None
    }
    states.update(
        await read_import_fact_states(
            session,
            user_id=user_id,
            transaction_ids=original_ids - states.keys() - review.effects.keys(),
        )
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
            has_category = effect.category_id is not None
        elif move["decision"] == "link":
            state = states.get(identity)
            if state is None:
                continue
            kind = state.kind
            category_source = state.refund_of_transaction_id or identity
            category_state = review.effects.get(category_source) or states.get(
                category_source
            )
            has_category = (
                category_state is not None and category_state.category_id is not None
            )
        else:
            kind = move["kind"]
            has_category = move["category"] is not None
        if kind == "unclassified":
            code = "unclassified_movement"
        elif (
            kind == "transfer"
            and identity not in new_pairs
            and identity not in existing_pairs
        ):
            code = "unmatched_transfer"
        elif kind in ("income", "expense", "refund") and not has_category:
            code = "missing_category"
        else:
            continue
        move["classification_warning"] = code
        warning_rows.add(coordinate)
        codes.add(code)
    mappings = cast(dict[str, str], plan["mappings"])
    account_statuses = await read_account_confirmation_statuses(
        session,
        user_id=user_id,
        account_ids={UUID(value) for value in mappings.values()},
    )
    account_warnings: list[Diagnostic] = []
    for status in account_statuses:
        remaining_preview_time(deadline)
        if not status.has_balance:
            account_warnings.append(
                _MISSING_BALANCE.model_copy(update={"account_id": status.account_id})
            )
        if not status.has_history:
            account_warnings.append(
                _MISSING_HISTORY.model_copy(update={"account_id": status.account_id})
            )
    summary.warning_row_count = len(warning_rows)
    summary.warnings = (
        [
            warning
            for warning in summary.warnings
            if warning.code not in CLASSIFICATION_WARNINGS
            and warning.code not in (_MISSING_BALANCE.code, _MISSING_HISTORY.code)
        ]
        + [CLASSIFICATION_WARNINGS[code] for code in sorted(codes)]
        + account_warnings
    )
