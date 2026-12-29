"""Prepare and publish a temporary import plan without posting financial facts."""

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from time import monotonic
from typing import Literal, cast
from uuid import UUID

from pydantic import JsonValue, ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import finish_cleanup
from financeiq.db.locks import lock_financial_owner, lock_financial_rows
from financeiq.db.session import session_scope, transaction
from financeiq.modules.accounts.queries import active_rub_account_ids
from financeiq.modules.categories.domain import MatchingRule
from financeiq.modules.categories.rule_service import load_matching_rules
from financeiq.modules.imports.attempt_status import (
    INTERRUPTED_ERROR_CODE,
    effective_attempt_status,
)
from financeiq.modules.imports.cleanup import reject_interrupted_attempt
from financeiq.modules.imports.deadline import (
    limit_preview_database_wait,
    remaining_preview_time,
)
from financeiq.modules.imports.financial_decisions import (
    FinancialReview,
    InvalidFinancialDecision,
    change_financial_decisions,
    publish_financial_review,
    review_financial_decisions,
    saved_financial_decisions,
)
from financeiq.modules.imports.limits import PREVIEW_TIMEOUT_SECONDS
from financeiq.modules.imports.mappings import (
    AccountMappingSelection,
    InvalidAccountMappings,
)
from financeiq.modules.imports.matching import (
    MatchingUnavailable,
    WorkbookMatches,
    match_staged_movements,
)
from financeiq.modules.imports.matching_repository import read_active_match_facts
from financeiq.modules.imports.preview_decisions import (
    InvalidMatchDecision,
    apply_match_decisions,
    refresh_insert_categories,
    retain_match_decisions,
    saved_match_choices,
    suggest_insert_category,
    summarize_match_decisions,
)
from financeiq.modules.imports.preview_repository import (
    AttemptView,
    PreviewConflict,
    PreviewNotFound,
    StagedSource,
    admit_workbook,
    list_mappings,
    lock_attempt,
    persist_mapping_choices,
    read_attempt,
    read_preview_plan,
    read_staged_source,
    staged_warning_rows,
    summarize_staging,
)
from financeiq.modules.imports.preview_schemas import (
    CategoryProposal,
    Diagnostic,
    MappingItem,
    MappingRequest,
    MatchDecisionsRequest,
    MovementProposal,
    Preview,
    PreviewSummary,
)
from financeiq.modules.imports.preview_warnings import update_classification_warnings
from financeiq.modules.imports.staging import stage_workbook
from financeiq.modules.imports.staging_repository import StagingConflict
from financeiq.modules.imports.upload import ReceivedWorkbook
from financeiq.modules.imports.xlsx_supervisor import ParseFailure, ParseWorkerError
from financeiq.modules.imports.xlsx_types import ParserIssue
from financeiq.shared.financial_evidence import (
    TransactionKind,
    canonical_financial_json,
)
from financeiq.shared.money import format_money

_HISTORY_WARNING = Diagnostic(
    code="source_history_may_have_changed",
    reason="Повторная выгрузка изменённого журнала не исправляет ранее принятые операции.",
    action="Сверьте новые движения с журналом Money Manager перед подтверждением.",
)
_ACCOUNT_WARNING = Diagnostic(
    code="use_same_account_for_repeated_history",
    reason="Совпадения проверяются только на выбранном счёте FinanceIQ.",
    action="Для одного реального счёта повторно выбирайте тот же счёт FinanceIQ.",
)
_REUPLOAD = "Загрузите книгу Money Manager заново."
_MAPPED_PLAN_VERSION = 2


class InvalidPreviewMappings(ValueError):
    def __init__(self, issues: list[Diagnostic]):
        super().__init__("Import account mappings are invalid.")
        self.issues = issues


class AcceptedPreviewDigestMismatch(PreviewConflict):
    def __init__(self) -> None:
        super().__init__("stale_preview")


@dataclass(frozen=True)
class VerifiedImportMovement:
    movement_id: UUID
    account_id: UUID
    occurred_on: date
    amount: Decimal
    source_comment: str
    decision: Literal["insert", "link"]
    selected_fact_id: UUID | None
    kind: TransactionKind
    category: CategoryProposal | None


@dataclass(frozen=True)
class VerifiedImportPlan:
    batch_id: UUID
    attempt_id: UUID
    preview_version: int
    preview_digest: bytes
    movements: tuple[VerifiedImportMovement, ...]
    source_row_count: int
    reviewed_preview: dict[str, JsonValue]
    finances: FinancialReview


@asynccontextmanager
async def _preview_timer(deadline: float) -> AsyncIterator[asyncio.Timeout]:
    remaining_preview_time(deadline)
    timer = asyncio.timeout_at(deadline)
    try:
        async with timer:
            yield timer
    except TimeoutError:
        if not timer.expired():
            raise
        raise ParseWorkerError(ParseFailure.TIMEOUT) from None


@asynccontextmanager
async def _preview_database_budget(
    session: AsyncSession, deadline: float
) -> AsyncIterator[None]:
    try:
        await limit_preview_database_wait(session, deadline)
        yield
        await limit_preview_database_wait(session, deadline)
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) not in ("57014", "55P03"):
            raise
        raise ParseWorkerError(ParseFailure.TIMEOUT) from None


@asynccontextmanager
async def _preview_transaction(
    session: AsyncSession, deadline: float, *, snapshot: bool = False
) -> AsyncIterator[None]:
    async with transaction(session, read_only_snapshot=snapshot):
        async with _preview_database_budget(session, deadline):
            yield


def build_response(view: AttemptView) -> Preview:
    record = view.record
    response = Preview(
        batch_id=record.batch_id,
        attempt_id=record.id,
        status=effective_attempt_status(record.status, expired=view.expired),
        expires_at=record.expires_at,
    )
    if record.status == "accepted":
        response.accepted_result = view.accepted_result
        response.cancellation_id = view.cancellation_id
    elif record.status == "abandoned":
        response.issue = Diagnostic(
            code="preview_abandoned",
            reason="Работа с импортом прекращена.",
            action=_REUPLOAD,
        )
    elif response.status == "expired":
        response.issue = Diagnostic(
            code="preview_expired",
            reason="Срок предварительного просмотра истёк.",
            action=_REUPLOAD,
        )
    elif record.status == "processing":
        response.issue = Diagnostic(
            code="preview_incomplete",
            reason="Проверка книги ещё не завершена.",
            action="Проверьте состояние импорта позже.",
        )
    elif record.content_present:
        if view.issue is not None:
            response.issue = Diagnostic.model_validate(view.issue)
        if record.status == "rejected" and response.issue is None:
            response.issue = Diagnostic(
                code=record.error_code or "preview_rejected",
                reason="Проверку книги не удалось завершить.",
                action=_REUPLOAD,
            )
        if view.summary is not None and record.preview_digest is not None:
            response.summary = PreviewSummary.model_validate(view.summary)
            response.preview_version = record.preview_version
            response.preview_digest = record.preview_digest.hex()
    return response


def _digest(view: AttemptView, version: int, content_hash: str) -> bytes:
    return sha256(
        canonical_financial_json(
            {
                "format": "import_preview_v1",
                "owner_id": str(view.record.user_id),
                "batch_id": str(view.record.batch_id),
                "attempt_id": str(view.record.id),
                "file_sha256": view.workbook_sha.hex(),
                "version": version,
                "content_sha256": content_hash,
            }
        )
    ).digest()


def _content_hash(plan: dict[str, JsonValue]) -> str:
    if effects := cast(dict[str, JsonValue], plan.get("financial_effects")):
        movements = cast(dict[str, dict[str, JsonValue]], plan["movements"])
        plan = plan | {
            "movements": {
                key: (movement | {"category": None}) if key in effects else movement
                for key, movement in movements.items()
            }
        }
    return sha256(canonical_financial_json(plan)).hexdigest()


def _publish(
    view: AttemptView,
    plan: dict[str, JsonValue],
    deadline: float,
    *,
    first: bool = False,
) -> int:
    record = view.record
    digest_input = _content_hash(plan)
    version = record.preview_version
    found = _digest(view, version, digest_input)
    remaining_preview_time(deadline)
    if record.preview_digest == found:
        return version
    if not first:
        version += 1
        found = _digest(view, version, digest_input)
    record.status = "preview"
    record.preview_version = version
    record.preview_digest = found
    record.preview_plan = dict(plan)
    return version


async def prepare_workbook(
    sessions: Callable[[], AsyncSession],
    user_id: UUID,
    workbook: ReceivedWorkbook,
    *,
    deadline: float,
    retry_attempt_id: UUID | None = None,
) -> tuple[Preview, bool]:
    active_attempt = None
    try:
        async with _preview_timer(deadline), session_scope(sessions) as session:
            async with _preview_transaction(session, deadline):
                attempt_id, created = await admit_workbook(
                    session, user_id, workbook, retry_attempt_id=retry_attempt_id
                )
                if not created:
                    return build_response(
                        await read_attempt(session, user_id, attempt_id)
                    ), False
                active_attempt = attempt_id
            response = await _stage_preview(
                session, sessions, user_id, attempt_id, workbook, deadline
            )
        return response, True
    except (Exception, asyncio.CancelledError) as error:
        if active_attempt is not None:
            code = (
                error.reason.value
                if isinstance(error, ParseWorkerError)
                else INTERRUPTED_ERROR_CODE
            )
            await finish_cleanup(
                reject_interrupted_attempt(sessions, user_id, active_attempt, code)
            )
        raise


async def _stage_preview(
    session: AsyncSession,
    sessions: Callable[[], AsyncSession],
    user_id: UUID,
    attempt_id: UUID,
    workbook: ReceivedWorkbook,
    deadline: float,
) -> Preview:
    try:
        result = await stage_workbook(
            sessions,
            workbook,
            user_id=user_id,
            attempt_id=attempt_id,
            deadline=deadline,
        )
    except StagingConflict:
        raise PreviewConflict("preview_unavailable") from None

    if isinstance(result, ParserIssue):
        async with _preview_transaction(session, deadline, snapshot=True):
            return build_response(await read_attempt(session, user_id, attempt_id))

    async with _preview_transaction(session, deadline):
        view = await lock_attempt(session, user_id, attempt_id)
        if view.expired or view.record.status != "processing":
            raise PreviewConflict("preview_unavailable")
        summary = await summarize_staging(session, view.record)
        if summary.invalid_row_count:
            summary.required_actions = ["fix_source"]
        elif summary.movement_count:
            summary.required_actions = ["map_accounts", "confirm_source"]
            summary.warnings = [_HISTORY_WARNING, _ACCOUNT_WARNING]
        serialized_summary = summary.model_dump(mode="json")
        plan: dict[str, JsonValue] = {"summary": serialized_summary}
        issue = (
            Diagnostic.from_parser(result.issue).model_dump(mode="json")
            if result.issue is not None
            else None
        )
        if issue is not None:
            plan["issue"] = issue
        _publish(view, plan, deadline, first=True)
        assert view.record.preview_plan is not None
        if "map_accounts" in summary.required_actions:
            view.record.preview_plan["initial_budget_ms"] = int(
                remaining_preview_time(deadline) * 1000
            )
        return build_response(replace(view, summary=serialized_summary, issue=issue))


async def abandon_attempt(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> Preview:
    async with transaction(session):
        view = await lock_attempt(
            session, user_id, attempt_id, include_accepted_result=False
        )
        if view.record.status == "accepted":
            raise PreviewConflict("preview_unavailable")
        if not view.expired and view.record.status not in ("abandoned", "expired"):
            view.record.status = "abandoned"
        return build_response(view)


def _choice_issue(code: str, reason: str, mapping_id: UUID) -> Diagnostic:
    return Diagnostic(
        code=code,
        reason=reason,
        mapping_id=mapping_id,
        action="Выберите существующий активный счёт FinanceIQ в RUB.",
    )


def _selections(
    request: MappingRequest, mappings: Sequence[MappingItem]
) -> dict[UUID, UUID]:
    identifiers = {item.mapping_id for item in mappings}
    chosen: dict[UUID, UUID] = {}
    issues = []
    for item in request.mappings:
        if item.mapping_id not in identifiers:
            issues.append(
                _choice_issue(
                    "unknown_source_account",
                    "Исходный счёт отсутствует в книге.",
                    item.mapping_id,
                )
            )
        elif item.mapping_id in chosen:
            issues.append(
                _choice_issue(
                    "duplicate_source_account",
                    "Укажите одно сопоставление для исходного счёта.",
                    item.mapping_id,
                )
            )
        else:
            chosen[item.mapping_id] = item.account_id
    issues.extend(
        _choice_issue(
            "mapping_required", "Укажите сопоставление для исходного счёта.", identity
        )
        for identity in sorted(identifiers - chosen.keys())
    )
    if issues:
        raise InvalidPreviewMappings(issues)
    return chosen


def _build_mapped_plan(
    matches: WorkbookMatches,
    rules: tuple[MatchingRule, ...],
    mappings: Sequence[MappingItem],
    chosen: dict[UUID, UUID],
    source_digest: str,
    deadline: float,
) -> tuple[dict[str, JsonValue], list[tuple[UUID, UUID, bytes]]]:
    assignments: list[tuple[UUID, UUID, bytes]] = []
    movement_plans: dict[str, JsonValue] = {}
    groups: dict[str, JsonValue] = {}
    transfer_sides = {
        (movement.row_number, movement.side): group.key
        for group in matches.groups
        for movement in group.movements
        if movement.side != "single"
    }
    for group_id, group in enumerate(matches.groups, 1):
        remaining_preview_time(deadline)
        account_id = group.key.account_id
        options: list[Literal["insert", "link"]] = ["insert"]
        if group.candidates:
            options.append("link")
        for movement in group.movements:
            remaining_preview_time(deadline)
            kind: TransactionKind = "unclassified"
            available_kinds: list[TransactionKind] = ["unclassified"]
            transfer_actions: list[Literal["confirm_pair", "confirm_single"]] = []
            warnings = []
            if movement.side == "single":
                kind = "expense" if group.key.amount < 0 else "income"
                available_kinds = [kind, "unclassified", "refund"]
                transfer_actions.append("confirm_single")
            else:
                other_side = "incoming" if movement.side == "outgoing" else "outgoing"
                other = transfer_sides[movement.row_number, other_side]
                if group.key.amount == -other.amount:
                    if group.key.account_id != other.account_id:
                        transfer_actions.append("confirm_pair")
                    elif movement.side == "outgoing":
                        warnings.append(
                            Diagnostic(
                                code="transfer_same_account",
                                reason="Обе стороны сопоставлены одному счёту FinanceIQ.",
                                action="Проверьте сопоставление счетов, если это перевод между своими счетами.",
                            )
                        )
                    transfer_actions.append("confirm_single")
                elif movement.side == "incoming":
                    transfer_actions.append("confirm_single")
            category = (
                suggest_insert_category(rules, kind, movement.source_comment)
                if group.proposal == "insert"
                else None
            )
            proposal = MovementProposal(
                decision=group.proposal,
                kind=kind,
                category=category,
                match_group_id=group_id if group.proposal == "pending" else None,
                available_decisions=options,
                available_kinds=available_kinds,
                transfer_actions=transfer_actions,
                warnings=warnings,
            )
            movement_plans[str(movement.id)] = {
                **proposal.model_dump(
                    mode="json",
                    exclude={
                        "selected_fact_id",
                        "financial_effect",
                        "financial_decision",
                        "financial_review_required",
                    },
                ),
                "sheet": movement.sheet_name,
                "row": movement.row_number,
                "side": movement.side,
                "comment": movement.source_comment,
                "account_id": str(account_id),
                "occurred_on": group.key.occurred_on.isoformat(),
                "amount": format_money(group.key.amount),
                "fingerprint": movement.fingerprint.hex(),
            }
            if movement.side == "outgoing" and group.key.amount != -other.amount:
                cast(dict[str, JsonValue], movement_plans[str(movement.id)])[
                    "mixed_transfer_debit"
                ] = True
            assignments.append((movement.id, account_id, movement.fingerprint))
        if group.proposal != "pending":
            continue
        facts: dict[str, JsonValue] = {}
        candidate_items: list[JsonValue] = []
        for fact in (*group.candidates, *group.cancelled_facts):
            remaining_preview_time(deadline)
            observation_refs: list[JsonValue] = []
            for observation in fact.observations:
                remaining_preview_time(deadline)
                observation_refs.append(
                    {"id": str(observation.id), "cancelled": observation.cancelled}
                )
            candidate_items.append(
                {
                    "fact_id": str(fact.id),
                    "revision": fact.revision,
                    "cancellation_id": str(fact.cancellation_id)
                    if fact.cancellation_id
                    else None,
                    "observation_count": len(observation_refs),
                }
            )
            facts[str(fact.id)] = observation_refs
        groups[str(group_id)] = {
            "candidates": candidate_items,
            "observations": facts,
            "exact": {
                comment: {str(identity): True for identity in ids}
                for comment, ids in group.exact_candidate_ids_by_comment.items()
            },
        }
    return {
        "mapped_plan_version": _MAPPED_PLAN_VERSION,
        "source_digest": source_digest,
        "mappings": {
            str(item.mapping_id): str(chosen[item.mapping_id]) for item in mappings
        },
        "movements": movement_plans,
        "groups": groups,
        "fingerprint_version": matches.fingerprint_version,
    }, assignments


def _require_editable_preview(
    view: AttemptView, expected_version: int
) -> PreviewSummary:
    if view.expired or view.record.status != "preview" or view.summary is None:
        raise PreviewConflict("preview_unavailable")
    if view.record.preview_version != expected_version:
        raise PreviewConflict("stale_preview")
    summary = PreviewSummary.model_validate(view.summary)
    if summary.invalid_row_count or not summary.movement_count:
        raise PreviewConflict("preview_unavailable")
    return summary


async def _load_mapped_inputs(
    session: AsyncSession,
    view: AttemptView,
    mappings: Sequence[MappingItem],
    chosen: dict[UUID, UUID],
    deadline: float,
) -> tuple[StagedSource, WorkbookMatches, tuple[MatchingRule, ...]]:
    await limit_preview_database_wait(session, deadline)
    source = await read_staged_source(session, view.record, deadline=deadline)
    matches = await match_staged_movements(
        session,
        user_id=view.record.user_id,
        attempt_id=view.record.id,
        deadline=deadline,
        selections=[
            AccountMappingSelection(item.source_account_name, chosen[item.mapping_id])
            for item in mappings
        ],
    )
    rules = await load_matching_rules(session, user_id=view.record.user_id)
    return source, matches, rules


async def change_mappings(
    session: AsyncSession, user_id: UUID, attempt_id: UUID, request: MappingRequest
) -> Preview:
    started_at = monotonic()
    deadline = started_at + PREVIEW_TIMEOUT_SECONDS
    async with _preview_timer(deadline) as timer:
        async with _preview_transaction(session, deadline, snapshot=True):
            view = await read_attempt(session, user_id, attempt_id)
            summary = _require_editable_preview(view, request.expected_preview_version)
            if view.initial_budget_ms is not None:
                deadline = started_at + view.initial_budget_ms / 1000
                remaining_preview_time(deadline)
                timer.reschedule(deadline)
                await limit_preview_database_wait(session, deadline)
            previous = (
                await read_preview_plan(session, user_id, attempt_id)
                if summary.pending_count is not None
                else {}
            )
            mappings = await list_mappings(session, user_id, attempt_id)
            chosen = _selections(request, mappings)
            try:
                source, matches, rules = await _load_mapped_inputs(
                    session, view, mappings, chosen, deadline
                )
            except InvalidAccountMappings as error:
                by_name = {
                    item.source_account_name: item.mapping_id for item in mappings
                }
                raise InvalidPreviewMappings(
                    [
                        _choice_issue(
                            issue.reason,
                            "Выбранный счёт недоступен.",
                            by_name[issue.source_account_name],
                        )
                        for issue in error.issues
                    ]
                ) from None
            except MatchingUnavailable:
                raise PreviewConflict("preview_unavailable") from None
        plan, prepared = _build_mapped_plan(
            matches, rules, mappings, chosen, source.digest, deadline
        )
        retain_match_decisions(previous, plan, rules, deadline)

        async with _preview_transaction(session, deadline):
            await lock_financial_owner(session, user_id)
            available = await active_rub_account_ids(
                session, user_id=user_id, account_ids=set(chosen.values())
            )
            if set(chosen.values()) != available:
                raise InvalidPreviewMappings(
                    [
                        _choice_issue(
                            "account_unavailable",
                            "Выбранный счёт недоступен.",
                            identity,
                        )
                        for identity, account_id in chosen.items()
                        if account_id not in available
                    ]
                )
            view = await lock_attempt(
                session, user_id, attempt_id, account_ids=sorted(available)
            )
            _require_editable_preview(view, request.expected_preview_version)
            saved = saved_financial_decisions(previous)
            reviewed = await review_financial_decisions(
                session, user_id, plan, saved, rules, deadline, previous=previous
            )
            publish_financial_review(plan, saved, reviewed)
            await _summarize_mapped_preview(
                session, view, plan, summary, reviewed, deadline
            )
            version = _publish(view, plan, deadline)
            if (
                version != request.expected_preview_version
                or not source.has_assignments(prepared)
            ):
                await persist_mapping_choices(
                    session,
                    view.record,
                    prepared=prepared,
                    changed={
                        item.mapping_id: chosen[item.mapping_id]
                        for item in mappings
                        if item.account_id != chosen[item.mapping_id]
                    },
                )
            assert view.record.preview_digest is not None
            response = Preview(
                batch_id=view.record.batch_id,
                attempt_id=attempt_id,
                status="preview",
                expires_at=view.record.expires_at,
                preview_version=version,
                preview_digest=view.record.preview_digest.hex(),
                summary=summary,
            )
        return response


async def change_match_decisions(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    request: MatchDecisionsRequest,
) -> Preview:
    deadline = monotonic() + PREVIEW_TIMEOUT_SECONDS
    async with _preview_timer(deadline), _preview_transaction(session, deadline):
        view = await lock_attempt(session, user_id, attempt_id)
        summary = _require_editable_preview(view, request.expected_preview_version)
        if summary.pending_count is None:
            raise PreviewConflict("preview_unavailable")
        plan = await read_preview_plan(session, user_id, attempt_id)
        if plan.get("mapped_plan_version") != _MAPPED_PLAN_VERSION:
            raise PreviewConflict("stale_preview")
        previous = plan.copy()
        matches = request.decisions
        financial = request.financial_decisions
        choices = change_financial_decisions(plan, financial)
        rules = (
            await load_matching_rules(session, user_id=user_id)
            if choices
            or financial
            or any(choice.decision == "insert" for choice in matches)
            else ()
        )
        links = apply_match_decisions(plan, matches, rules, deadline)
        if choices or financial:
            refresh_insert_categories(plan, rules, deadline)
        if links:
            accounts = {key.account_id for key, _ in links.values()}
            await limit_preview_database_wait(session, deadline)
            if (
                await active_rub_account_ids(
                    session, user_id=user_id, account_ids=accounts
                )
                != accounts
                or await read_active_match_facts(session, user_id, sorted(links))
                != links
            ):
                raise PreviewConflict("stale_preview")
        reviewed = await review_financial_decisions(
            session,
            user_id,
            plan,
            choices,
            rules,
            deadline,
            previous=previous,
            submitted=financial,
        )
        publish_financial_review(plan, choices, reviewed)
        await _summarize_mapped_preview(
            session, view, plan, summary, reviewed, deadline
        )
        _publish(view, plan, deadline)
        return build_response(replace(view, summary=summary.model_dump(mode="json")))


async def verify_confirm_preview(
    session: AsyncSession,
    *,
    user_id: UUID,
    attempt_id: UUID,
    expected_preview_version: int,
    preview_digest: str,
    confirm_source: bool,
    deadline: float,
) -> VerifiedImportPlan | AttemptView:
    """Resolve a retry or verify a new Confirm in the caller's transaction."""
    async with _preview_timer(deadline), _preview_database_budget(session, deadline):
        await lock_financial_owner(session, user_id)
        before = await read_attempt(
            session, user_id, attempt_id, include_accepted_result=False
        )
        if before.record.status == "accepted":
            if confirm_source is not True:
                raise PreviewConflict("preview_unavailable")
            if before.record.preview_digest != bytes.fromhex(preview_digest):
                raise AcceptedPreviewDigestMismatch()
            return await lock_attempt(session, user_id, attempt_id)

        _require_editable_preview(before, expected_preview_version)
        previous = await read_preview_plan(session, user_id, attempt_id)
        mappings = await list_mappings(session, user_id, attempt_id)
        chosen = {
            item.mapping_id: item.account_id
            for item in mappings
            if item.account_id is not None
        }
        dependencies = cast(
            dict[str, dict[str, JsonValue]], previous.get("financial_dependencies", {})
        )
        accounts = set(chosen.values()) | {
            UUID(cast(str, item["account_id"])) for item in dependencies.values()
        }
        try:
            await limit_preview_database_wait(session, deadline)
            view = await lock_attempt(
                session, user_id, attempt_id, account_ids=sorted(accounts)
            )
        except PreviewNotFound:
            raise
        except LookupError:
            raise PreviewConflict("stale_preview") from None

        summary = _require_editable_preview(view, expected_preview_version)
        if confirm_source is not True or summary.pending_count is None:
            raise PreviewConflict("preview_unavailable")
        if previous.get("mapped_plan_version") != _MAPPED_PLAN_VERSION:
            raise PreviewConflict("stale_preview")
        if previous.get("financial_review_required"):
            raise PreviewConflict("preview_unavailable")
        stored_digest = view.record.preview_digest
        if stored_digest is None or stored_digest.hex() != preview_digest:
            raise PreviewConflict("stale_preview")
        if (
            len(chosen) != len(mappings)
            or not isinstance(previous.get("source_digest"), str)
            or _digest(view, expected_preview_version, _content_hash(previous))
            != stored_digest
        ):
            raise PreviewConflict("stale_preview")

        try:
            source, matches, rules = await _load_mapped_inputs(
                session, view, mappings, chosen, deadline
            )
        except InvalidAccountMappings:
            raise PreviewConflict("stale_preview") from None
        except MatchingUnavailable:
            raise PreviewConflict("preview_unavailable") from None

        plan, prepared = _build_mapped_plan(
            matches, rules, mappings, chosen, source.digest, deadline
        )
        if not source.has_assignments(prepared):
            raise PreviewConflict("stale_preview")

        try:
            links = apply_match_decisions(
                plan, saved_match_choices(previous), rules, deadline
            )
            decisions = saved_financial_decisions(previous)
            review = await review_financial_decisions(
                session, user_id, plan, decisions, rules, deadline, previous=previous
            )
            publish_financial_review(plan, decisions, review)
        except (
            InvalidMatchDecision,
            InvalidFinancialDecision,
            PreviewNotFound,
            ValidationError,
        ):
            raise PreviewConflict("stale_preview") from None
        await _summarize_mapped_preview(session, view, plan, summary, review, deadline)
        if (
            _digest(view, expected_preview_version, _content_hash(plan))
            != stored_digest
        ):
            raise PreviewConflict("stale_preview")

        planned_movements = cast(dict[str, JsonValue], plan["movements"])
        verified: list[VerifiedImportMovement] = []
        for group in matches.groups:
            for movement in group.movements:
                remaining_preview_time(deadline)
                proposal = MovementProposal.model_validate(
                    planned_movements[str(movement.id)]
                )
                if proposal.decision == "pending":
                    raise PreviewConflict("preview_unavailable")
                verified.append(
                    VerifiedImportMovement(
                        movement_id=movement.id,
                        account_id=group.key.account_id,
                        occurred_on=group.key.occurred_on,
                        amount=group.key.amount,
                        source_comment=movement.source_comment,
                        decision=proposal.decision,
                        selected_fact_id=proposal.selected_fact_id,
                        kind=proposal.kind,
                        category=proposal.category,
                    )
                )

        category_ids = {item.category.category_id for item in verified if item.category}
        category_ids.update(
            effect.category_id
            for effect in review.effects.values()
            if effect.category_id and effect.category_origin != "inherited"
        )
        rule_ids = {item.category.rule_id for item in verified if item.category}
        rule_ids.update(
            effect.categorization_rule_id
            for effect in review.effects.values()
            if effect.categorization_rule_id
        )
        try:
            await lock_financial_rows(
                session,
                user_id,
                category_ids=category_ids,
                rule_ids=rule_ids,
                transaction_ids=set(links) | review.existing.keys(),
            )
        except LookupError:
            raise PreviewConflict("stale_preview") from None
        await limit_preview_database_wait(session, deadline)
        latest = await read_attempt(session, user_id, attempt_id)
        _require_editable_preview(latest, expected_preview_version)
        return VerifiedImportPlan(
            batch_id=view.record.batch_id,
            attempt_id=attempt_id,
            preview_version=expected_preview_version,
            preview_digest=stored_digest,
            movements=tuple(verified),
            source_row_count=summary.source_row_count,
            reviewed_preview=previous,
            finances=review,
        )


async def _summarize_mapped_preview(
    session: AsyncSession,
    view: AttemptView,
    plan: dict[str, JsonValue],
    summary: PreviewSummary,
    review: FinancialReview,
    deadline: float,
) -> None:
    record = view.record
    await update_classification_warnings(
        session,
        record.user_id,
        plan,
        summary,
        review,
        await staged_warning_rows(session, record.user_id, record.id),
        deadline,
    )
    summarize_match_decisions(plan, summary)
