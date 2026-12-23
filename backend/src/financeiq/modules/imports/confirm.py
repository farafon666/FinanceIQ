"""Post a verified Money Manager workbook in one financial transaction."""

from time import monotonic
from typing import cast
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import RetryableDatabaseError
from financeiq.db.financial_actions import insert_financial_action
from financeiq.db.session import transaction
from financeiq.modules.imports.limits import PREVIEW_TIMEOUT_SECONDS
from financeiq.modules.imports.preview import build_response, verify_confirm_preview
from financeiq.modules.imports.preview_repository import (
    AttemptView,
    PreviewConflict,
    accept_attempt,
    prepare_confirm_movements,
)
from financeiq.modules.imports.preview_schemas import ConfirmImportRequest, Preview
from financeiq.modules.transactions.contracts import (
    ImportedTransfer,
    InitialImportKind,
    NewImportedFact,
)
from financeiq.modules.transactions.service import (
    create_imported_facts,
    import_financial_relationships,
    read_import_fact_states,
)
from financeiq.shared.financial_evidence import (
    ActionEvidence,
    EvidencePlan,
    TransactionState,
)


async def confirm_import(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    request: ConfirmImportRequest,
) -> Preview:
    deadline = monotonic() + PREVIEW_TIMEOUT_SECONDS
    try:
        return await _confirm_once(session, user_id, attempt_id, request, deadline)
    except RetryableDatabaseError:
        return await _confirm_once(session, user_id, attempt_id, request, deadline)


async def _confirm_once(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    request: ConfirmImportRequest,
    deadline: float,
) -> Preview:
    async with transaction(session):
        plan = await verify_confirm_preview(
            session,
            user_id=user_id,
            attempt_id=attempt_id,
            expected_preview_version=request.expected_preview_version,
            preview_digest=request.preview_digest,
            confirm_source=request.confirm_source,
            deadline=deadline,
        )
        if isinstance(plan, AttemptView):
            return build_response(plan)

        # The preview budget applies to recomputing the plan, before any posting.
        # Restore the database defaults for the write and constraint checks.
        await session.execute(text("SET LOCAL statement_timeout TO DEFAULT"))
        await session.execute(text("SET LOCAL lock_timeout TO DEFAULT"))
        finances = plan.finances
        identities: dict[UUID, UUID] = {
            movement.selected_fact_id or movement.movement_id: movement.selected_fact_id
            or uuid4()
            for movement in plan.movements
        }
        identities.update({identity: identity for identity in finances.existing})
        linked_ids = {
            movement.selected_fact_id
            for movement in plan.movements
            if movement.selected_fact_id is not None
        }
        states = await read_import_fact_states(
            session,
            user_id=user_id,
            transaction_ids=linked_ids | finances.existing.keys(),
        )
        if states.keys() != linked_ids | finances.existing.keys():
            raise PreviewConflict("stale_preview")

        action_id = uuid4()
        facts: list[NewImportedFact] = []
        results: list[tuple[UUID, UUID, str]] = []
        for movement in plan.movements:
            logical_id = movement.selected_fact_id or movement.movement_id
            fact_id = identities[logical_id]
            if movement.decision == "insert":
                category = movement.category
                effect = finances.effects.get(logical_id)
                kind = effect.kind if effect else movement.kind
                special = kind if kind in ("transfer", "refund") else None
                original = finances.refund_originals.get(logical_id)
                category_origin = (
                    effect.category_origin
                    if effect
                    else ("rule" if category else "none")
                )
                fact = NewImportedFact(
                    id=fact_id,
                    source_movement_id=movement.movement_id,
                    account_id=movement.account_id,
                    occurred_on=movement.occurred_on,
                    amount=movement.amount,
                    description=movement.source_comment,
                    kind="unclassified" if special else cast(InitialImportKind, kind),
                    category_id=(
                        None
                        if category_origin == "inherited"
                        else effect.category_id
                        if effect
                        else category.category_id
                        if category
                        else None
                    ),
                    category_origin="none"
                    if category_origin == "inherited"
                    else category_origin,
                    categorization_rule_id=effect.categorization_rule_id
                    if effect
                    else category.rule_id
                    if category
                    else None,
                    final_kind=special,
                    refund_of_transaction_id=identities[original]
                    if original is not None
                    else None,
                )
                facts.append(fact)
                states[fact_id] = TransactionState(
                    kind=fact.final_kind or fact.kind,
                    category_id=fact.category_id,
                    category_origin=fact.category_origin,
                    categorization_rule_id=fact.categorization_rule_id,
                    refund_of_transaction_id=fact.refund_of_transaction_id,
                    refund_action_id=action_id if fact.final_kind == "refund" else None,
                    last_action_id=action_id,
                    revision=1,
                    cancelled_by_id=None,
                )
            results.append((movement.movement_id, fact_id, movement.decision))

        changes: dict[UUID, TransactionState] = {}
        for identity in finances.existing.keys() & finances.effects.keys():
            effect = finances.effects[identity]
            original = finances.refund_originals.get(identity)
            after = TransactionState(
                kind=effect.kind,
                category_id=effect.category_id
                if effect.category_origin != "inherited"
                else None,
                category_origin="none"
                if effect.category_origin == "inherited"
                else effect.category_origin,
                categorization_rule_id=effect.categorization_rule_id,
                refund_of_transaction_id=identities[original]
                if original is not None
                else None,
                refund_action_id=action_id if effect.kind == "refund" else None,
                last_action_id=action_id,
                revision=states[identity].revision + 1,
                cancelled_by_id=None,
            )
            changes[identity] = states[identity] = after

        links = [
            ImportedTransfer(
                uuid4(),
                identities[outgoing] if outgoing else None,
                identities[incoming] if incoming else None,
            )
            for outgoing, incoming in finances.transfers
        ]
        transfer_results: list[JsonValue] = [
            {
                "id": str(link.id),
                "outgoing_transaction_id": str(link.outgoing_transaction_id)
                if link.outgoing_transaction_id
                else None,
                "incoming_transaction_id": str(link.incoming_transaction_id)
                if link.incoming_transaction_id
                else None,
            }
            for link in links
        ]
        consents = ["confirm_source"]
        if links:
            consents.append("own_accounts")
        if any(original is None for original in finances.refund_originals.values()):
            consents.extend(("unlinked_refund", "unverified_limit"))

        movements: list[JsonValue] = [
            {
                "movement_id": str(movement),
                "transaction_id": str(fact),
                "decision": decision,
            }
            for movement, fact, decision in results
        ]
        evidence = ActionEvidence(
            accepted_plan=EvidencePlan(
                user_id=user_id,
                action_type="import_confirm",
                account_id=None,
                source_attempt_id=attempt_id,
                consents=consents,
                parameters={
                    "reviewed_preview": plan.reviewed_preview,
                    "parse_complete": True,
                    "errors": [],
                    "pending": [],
                    "movements": movements,
                    "transfer_links": transfer_results,
                },
            ),
            result={
                "movements": movements,
                "source_row_count": plan.source_row_count,
                "movement_count": len(results),
                "inserted_count": len(facts),
                "linked_count": len(results) - len(facts),
                "transaction_ids": [str(fact.id) for fact in facts]
                + [str(identity) for identity in sorted(changes)],
                "facts": [
                    {
                        "transaction_id": str(fact.id),
                        "account_id": str(fact.account_id),
                        "occurred_on": fact.occurred_on.isoformat(),
                    }
                    for fact in facts
                ],
                "classifications": [
                    {
                        "transaction_id": str(fact_id),
                        "state": states[fact_id].model_dump(mode="json"),
                    }
                    for _, fact_id, _ in results
                ],
                "transfer_links": transfer_results,
                "refunds": [
                    {
                        "transaction_id": str(identities[identity]),
                        "original_transaction_id": str(identities[original])
                        if original
                        else None,
                    }
                    for identity, original in finances.refund_originals.items()
                ],
            },
        )
        await insert_financial_action(
            session,
            action_id=action_id,
            user_id=user_id,
            request_id=uuid4(),
            plan_version=plan.preview_version,
            schema_version=1,
            plan_digest=plan.preview_digest,
            evidence=evidence,
        )
        await prepare_confirm_movements(session, user_id, attempt_id, results)
        await create_imported_facts(
            session,
            user_id=user_id,
            attempt_id=attempt_id,
            action_id=action_id,
            facts=facts,
        )
        await import_financial_relationships(
            session, user_id=user_id, action_id=action_id, changes=changes, links=links
        )
        return build_response(
            await accept_attempt(session, user_id, attempt_id, action_id)
        )
