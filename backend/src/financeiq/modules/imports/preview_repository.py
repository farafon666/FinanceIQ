"""Persistence for the owner-scoped import preview."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from typing import cast
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import (
    String,
    and_,
    case,
    func,
    literal,
    null,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlalchemy.sql.elements import ColumnElement

from financeiq.db.financial_actions import FinancialAction
from financeiq.db.locks import lock_financial_owner, lock_financial_rows
from financeiq.modules.imports.attempt_status import INTERRUPTED_ERROR_CODE
from financeiq.modules.imports.deadline import remaining_preview_time
from financeiq.modules.imports.lifecycle_repository import purge_attempt
from financeiq.modules.imports.limits import (
    MAX_PENDING_WORKBOOKS,
    PREVIEW_LIFETIME_SECONDS,
    WORKBOOK_MAX_MOVEMENTS,
    WORKBOOK_MAX_SOURCE_ROWS,
)
from financeiq.modules.imports.matching_repository import (
    SOURCE_CODE,
    find_repeated_workbook,
)
from financeiq.modules.imports.models import (
    ImportAccountMapping,
    ImportAttempt,
    ImportBatch,
    ImportCancellation,
    ImportMovement,
    ImportRow,
)
from financeiq.modules.imports.normalization import FORMAT_CODE
from financeiq.modules.imports.preview_schemas import (
    Diagnostic,
    MappingItem,
    MatchObservation,
    MovementProposal,
    PreviewMovement,
    PreviewRow,
    PreviewSummary,
    PreviewTotals,
)
from financeiq.modules.imports.preview_warnings import CLASSIFICATION_WARNINGS
from financeiq.modules.imports.upload import ReceivedWorkbook
from financeiq.modules.imports.xlsx_types import SheetName
from financeiq.shared.financial_evidence import canonical_financial_json
from financeiq.shared.money import format_money


class PreviewNotFound(LookupError):
    pass


class PreviewConflict(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class AttemptView:
    record: ImportAttempt
    workbook_sha: bytes
    expired: bool
    summary: dict[str, JsonValue] | None
    issue: dict[str, JsonValue] | None
    initial_budget_ms: int | None
    accepted_result: dict[str, JsonValue] | None
    cancellation_id: UUID | None


@dataclass(frozen=True)
class StagedSource:
    digest: str
    assignments: dict[UUID, tuple[UUID | None, bytes | None]]

    def has_assignments(self, prepared: Sequence[tuple[UUID, UUID, bytes]]) -> bool:
        return self.assignments == {
            identity: (account, fingerprint)
            for identity, account, fingerprint in prepared
        }


async def admit_workbook(
    session: AsyncSession,
    user_id: UUID,
    workbook: ReceivedWorkbook,
    *,
    retry_attempt_id: UUID | None = None,
) -> tuple[UUID, bool]:
    await lock_financial_owner(session, user_id)
    if retry_attempt_id is not None:
        return await _retry_workbook(session, user_id, workbook, retry_attempt_id)
    repeat = await find_repeated_workbook(
        session, user_id=user_id, file_sha256=workbook.file_sha256
    )
    if repeat is not None and repeat.attempt is not None:
        return repeat.attempt.id, False
    if await _content_limit_reached(session, user_id):
        raise PreviewConflict("import_content_limit")
    if repeat is None:
        batch_id = uuid4()
        session.add(
            ImportBatch(
                id=batch_id,
                user_id=user_id,
                source_code=SOURCE_CODE,
                format_code=FORMAT_CODE,
                file_sha256=workbook.file_sha256,
                byte_size=workbook.byte_size,
            )
        )
        await session.flush()
    else:
        batch_id = repeat.batch_id
    return _new_attempt(session, user_id, workbook, batch_id, 1), True


async def _content_limit_reached(
    session: AsyncSession, user_id: UUID, *, except_batch_id: UUID | None = None
) -> bool:
    attempt = ImportAttempt
    statement = select(func.count(attempt.batch_id.distinct())).where(
        attempt.user_id == user_id,
        attempt.status != "accepted",
        attempt.content_present,
    )
    if except_batch_id is not None:
        statement = statement.where(attempt.batch_id != except_batch_id)
    count = await session.scalar(statement)
    return count is not None and count >= MAX_PENDING_WORKBOOKS


def _new_attempt(
    session: AsyncSession,
    user_id: UUID,
    workbook: ReceivedWorkbook,
    batch_id: UUID,
    number: int,
) -> UUID:
    attempt_id = uuid4()
    session.add(
        ImportAttempt(
            id=attempt_id,
            user_id=user_id,
            batch_id=batch_id,
            attempt_number=number,
            received_at=workbook.received_at,
            expires_at=workbook.received_at
            + timedelta(seconds=PREVIEW_LIFETIME_SECONDS),
            parser_version=FORMAT_CODE,
        )
    )
    return attempt_id


async def _retry_workbook(
    session: AsyncSession,
    user_id: UUID,
    workbook: ReceivedWorkbook,
    attempt_id: UUID,
) -> tuple[UUID, bool]:
    view = await lock_attempt(
        session, user_id, attempt_id, include_accepted_result=False
    )
    previous = view.record
    if previous.status == "accepted" and view.cancellation_id is None:
        raise PreviewConflict("preview_unavailable")
    if view.workbook_sha != workbook.file_sha256:
        raise PreviewConflict("import_file_mismatch")
    attempt = ImportAttempt
    scope = (attempt.user_id == user_id, attempt.batch_id == previous.batch_id)
    successor = await session.scalar(
        select(attempt.id)
        .where(*scope, attempt.attempt_number > previous.attempt_number)
        .order_by(attempt.attempt_number)
        .limit(1)
    )
    if successor is not None:
        return successor, False
    # The caller holds this owner's admission slot throughout. A processing
    # attempt found here has no active upload to finish it.
    has_errors = view.summary is not None and (
        view.summary["invalid_row_count"] != 0 or view.summary["movement_count"] == 0
    )
    if previous.status == "preview" and not view.expired and not has_errors:
        raise PreviewConflict("preview_unavailable")
    if await _content_limit_reached(
        session, user_id, except_batch_id=previous.batch_id
    ):
        raise PreviewConflict("import_content_limit")
    if previous.status != "accepted":
        if previous.status not in ("expired", "abandoned"):
            if previous.status == "processing" and not view.expired:
                previous.error_code = INTERRUPTED_ERROR_CODE
            previous.status = "expired" if view.expired else "abandoned"
        await purge_attempt(session, previous)
    return (
        _new_attempt(
            session, user_id, workbook, previous.batch_id, previous.attempt_number + 1
        ),
        True,
    )


async def require_attempt_owner(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> None:
    if await _find_attempt_batch(session, user_id, attempt_id) is None:
        raise PreviewNotFound()


async def _find_attempt_batch(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> UUID | None:
    return (
        await session.execute(
            select(ImportAttempt.batch_id).where(
                ImportAttempt.user_id == user_id, ImportAttempt.id == attempt_id
            )
        )
    ).scalar_one_or_none()


async def read_attempt(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    *,
    include_accepted_result: bool = True,
) -> AttemptView:
    attempt = ImportAttempt
    visible = and_(
        attempt.content_present,
        attempt.expires_at > func.statement_timestamp(),
        attempt.status.in_(("preview", "rejected")),
    )
    statement = (
        select(
            attempt,
            ImportBatch.file_sha256,
            attempt.expires_at <= func.statement_timestamp(),
            case((visible, attempt.preview_plan["summary"])),
            case((visible, attempt.preview_plan["issue"])),
            case((visible, attempt.preview_plan["initial_budget_ms"].as_integer())),
            FinancialAction.details["result"] if include_accepted_result else null(),
            ImportCancellation.id,
        )
        .join(
            ImportBatch,
            and_(ImportBatch.user_id == user_id, ImportBatch.id == attempt.batch_id),
        )
        .outerjoin(
            FinancialAction,
            and_(
                FinancialAction.user_id == user_id,
                FinancialAction.id == attempt.accepted_action_id,
            ),
        )
        .outerjoin(
            ImportCancellation,
            and_(
                ImportCancellation.user_id == user_id,
                ImportCancellation.attempt_id == attempt.id,
            ),
        )
        .where(attempt.user_id == user_id, attempt.id == attempt_id)
        .options(defer(attempt.preview_plan))
        .execution_options(populate_existing=True)
    )
    row = (await session.execute(statement)).tuples().one_or_none()
    if row is None:
        raise PreviewNotFound()
    return AttemptView(*row)


async def lock_attempt(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    *,
    account_ids: Sequence[UUID] = (),
    include_accepted_result: bool = True,
) -> AttemptView:
    await lock_financial_owner(session, user_id)
    batch_id = await _find_attempt_batch(session, user_id, attempt_id)
    if batch_id is None:
        raise PreviewNotFound()
    await lock_financial_rows(
        session,
        user_id,
        account_ids=account_ids,
        batch_ids=(batch_id,),
        attempt_ids=(attempt_id,),
    )
    return await read_attempt(
        session, user_id, attempt_id, include_accepted_result=include_accepted_result
    )


async def read_preview_plan(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> dict[str, JsonValue]:
    attempt = ImportAttempt
    plan = await session.scalar(
        select(attempt.preview_plan).where(
            attempt.user_id == user_id, attempt.id == attempt_id
        )
    )
    if plan is None:
        raise PreviewConflict("preview_unavailable")
    return cast(dict[str, JsonValue], plan)


async def prepare_confirm_movements(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    results: Sequence[tuple[UUID, UUID, str]],
) -> None:
    await session.execute(
        text("""
            UPDATE import_movements AS movement
            SET decision = choice.decision, result_transaction_id = choice.transaction_id
            FROM unnest(CAST(:ids AS uuid[]), CAST(:facts AS uuid[]), CAST(:decisions AS text[]))
                AS choice(id, transaction_id, decision)
            WHERE movement.user_id = :owner AND movement.attempt_id = :attempt
              AND movement.id = choice.id
        """),
        {
            "owner": user_id,
            "attempt": attempt_id,
            "ids": [identity for identity, _, _ in results],
            "facts": [fact for _, fact, _ in results],
            "decisions": [decision for _, _, decision in results],
        },
    )


async def accept_attempt(
    session: AsyncSession, user_id: UUID, attempt_id: UUID, action_id: UUID
) -> AttemptView:
    await session.execute(
        update(ImportRow)
        .where(
            ImportRow.user_id == user_id,
            ImportRow.attempt_id == attempt_id,
            ImportRow.raw_payload.is_not(None),
        )
        .values(raw_payload=None)
    )
    await session.execute(
        update(ImportAttempt)
        .where(ImportAttempt.user_id == user_id, ImportAttempt.id == attempt_id)
        .values(status="accepted", accepted_action_id=action_id, preview_plan=None)
    )
    return await read_attempt(session, user_id, attempt_id)


async def read_staged_source(
    session: AsyncSession, attempt: ImportAttempt, *, deadline: float
) -> StagedSource:
    """Check complete staging and bind its contents independently of account choices."""
    row_count, movement_count = attempt.source_row_count, attempt.movement_count
    if (
        row_count is None
        or not 1 <= row_count <= WORKBOOK_MAX_SOURCE_ROWS
        or movement_count is None
        or not 1 <= movement_count <= WORKBOOK_MAX_MOVEMENTS
        or attempt.excel_date_system not in ("1900", "1904")
    ):
        raise PreviewConflict("preview_unavailable")
    digest = sha256(
        canonical_financial_json({"excel_date_system": attempt.excel_date_system})
    )
    row = ImportRow
    rows = await session.stream(
        select(
            row.id,
            row.sheet_name,
            row.row_number,
            row.source_values,
            row.raw_payload,
            row.validation_errors,
        )
        .where(row.user_id == attempt.user_id, row.attempt_id == attempt.id)
        .order_by(row.id)
        .limit(row_count + 1)
        .execution_options(yield_per=256)
    )
    sides_by_row: dict[UUID, set[str]] = {}
    try:
        async for row_id, sheet, number, source, raw, errors in rows.tuples():
            remaining_preview_time(deadline)
            if source is None or source.get("format_code") != FORMAT_CODE or errors:
                raise PreviewConflict("preview_unavailable")
            sides_by_row[row_id] = (
                {"outgoing", "incoming"} if sheet == "Переводы" else {"single"}
            )
            digest.update(b"\n")
            digest.update(
                canonical_financial_json(
                    {
                        "row_id": str(row_id),
                        "sheet": sheet,
                        "row": number,
                        "source": cast(dict[str, JsonValue], source),
                        "diagnostics": cast(JsonValue, raw),
                    }
                )
            )
    finally:
        await rows.close()
    if len(sides_by_row) != row_count:
        raise PreviewConflict("preview_unavailable")

    movement, mapping = ImportMovement, ImportAccountMapping
    movements = await session.execute(
        select(
            movement.id,
            movement.row_id,
            movement.mapping_id,
            mapping.source_account_name,
            movement.side,
            movement.occurred_on,
            movement.amount,
            movement.source_comment,
            movement.account_id,
            movement.fingerprint,
        )
        .join(
            mapping,
            and_(
                mapping.user_id == movement.user_id,
                mapping.attempt_id == movement.attempt_id,
                mapping.id == movement.mapping_id,
            ),
        )
        .where(movement.user_id == attempt.user_id, movement.attempt_id == attempt.id)
        .order_by(movement.id)
        .limit(movement_count + 1)
    )
    assignments: dict[UUID, tuple[UUID | None, bytes | None]] = {}
    for (
        identity,
        row_id,
        mapping_id,
        name,
        side,
        day,
        amount,
        comment,
        account,
        fingerprint,
    ) in movements.tuples():
        remaining_preview_time(deadline)
        sides = sides_by_row.get(row_id)
        if (
            sides is None
            or side not in sides
            or day is None
            or amount is None
            or comment is None
            or (side == "outgoing" and amount >= 0)
            or (side == "incoming" and amount <= 0)
        ):
            raise PreviewConflict("preview_unavailable")
        sides.remove(side)
        digest.update(b"\n")
        digest.update(
            canonical_financial_json(
                {
                    "movement_id": str(identity),
                    "row_id": str(row_id),
                    "mapping_id": str(mapping_id),
                    "source_account": name,
                    "side": side,
                    "occurred_on": day.isoformat(),
                    "amount": format_money(amount),
                    "comment": comment,
                }
            )
        )
        assignments[identity] = (account, fingerprint)
    if len(assignments) != movement_count or any(sides_by_row.values()):
        raise PreviewConflict("preview_unavailable")
    return StagedSource(digest.hexdigest(), assignments)


async def summarize_staging(
    session: AsyncSession, attempt: ImportAttempt
) -> PreviewSummary:
    assert attempt.source_row_count is not None and attempt.movement_count is not None
    row, movement = ImportRow, ImportMovement
    errors, warnings = (
        await session.execute(
            select(
                func.count().filter(func.jsonb_array_length(row.validation_errors) > 0),
                func.count().filter(row.raw_payload.has_key("warnings")),
            ).where(row.user_id == attempt.user_id, row.attempt_id == attempt.id)
        )
    ).one()
    totals = None
    if not errors:
        inflow, outflow, net = (
            await session.execute(
                select(
                    func.coalesce(
                        func.sum(movement.amount).filter(movement.amount > 0), 0
                    ),
                    func.coalesce(
                        func.sum(movement.amount).filter(movement.amount < 0), 0
                    ),
                    func.coalesce(func.sum(movement.amount), 0),
                ).where(
                    movement.user_id == attempt.user_id,
                    movement.attempt_id == attempt.id,
                )
            )
        ).one()
        totals = PreviewTotals(inflow=inflow, outflow=outflow, net=net)
    return PreviewSummary(
        source_row_count=attempt.source_row_count,
        movement_count=attempt.movement_count,
        invalid_row_count=errors,
        warning_row_count=warnings,
        totals=totals,
    )


async def staged_warning_rows(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> set[tuple[str, int]]:
    row = ImportRow
    result = await session.execute(
        select(row.sheet_name, row.row_number).where(
            row.user_id == user_id,
            row.attempt_id == attempt_id,
            row.raw_payload.has_key("warnings"),
        )
    )
    return {(sheet, number) for sheet, number in result.tuples()}


async def list_mappings(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    *,
    after: UUID | None = None,
    limit: int | None = None,
) -> list[MappingItem]:
    mapping = ImportAccountMapping
    statement = (
        select(mapping.id, mapping.source_account_name, mapping.account_id)
        .where(mapping.user_id == user_id, mapping.attempt_id == attempt_id)
        .order_by(mapping.id)
        .limit(limit)
    )
    if after is not None:
        statement = statement.where(mapping.id > after)
    return [
        MappingItem(
            mapping_id=identity, source_account_name=name, account_id=account_id
        )
        for identity, name, account_id in (await session.execute(statement)).tuples()
    ]


async def persist_mapping_choices(
    session: AsyncSession,
    attempt: ImportAttempt,
    *,
    changed: dict[UUID, UUID],
    prepared: Sequence[tuple[UUID, UUID, bytes]],
) -> None:
    tables = ImportAttempt.metadata.tables
    movement = tables[ImportMovement.__tablename__]
    scope = {"owner": attempt.user_id, "attempt": attempt.id}
    if changed:
        # The composite mapping/account FK is immediate on a remap.
        await session.execute(
            update(movement)
            .where(
                movement.c.user_id == attempt.user_id,
                movement.c.attempt_id == attempt.id,
                movement.c.mapping_id.in_(changed),
                movement.c.account_id.is_not(None),
            )
            .values(account_id=None)
        )
        await session.execute(
            text("""
                UPDATE import_account_mappings AS mapping SET account_id = choice.account_id
                FROM unnest(CAST(:ids AS uuid[]), CAST(:accounts AS uuid[]))
                     AS choice(id, account_id)
                WHERE mapping.user_id = :owner AND mapping.attempt_id = :attempt
                  AND mapping.id = choice.id
            """),
            {**scope, "ids": list(changed), "accounts": list(changed.values())},
        )
    if prepared:
        await session.execute(
            text("""
                UPDATE import_movements AS movement
                SET account_id = choice.account_id, fingerprint = choice.fingerprint
                FROM unnest(CAST(:ids AS uuid[]), CAST(:accounts AS uuid[]),
                            CAST(:fingerprints AS bytea[])) AS choice(id, account_id, fingerprint)
                WHERE movement.user_id = :owner AND movement.attempt_id = :attempt
                  AND movement.id = choice.id
                  AND (movement.account_id, movement.fingerprint)
                      IS DISTINCT FROM (choice.account_id, choice.fingerprint)
            """),
            {
                **scope,
                "ids": [identity for identity, _, _ in prepared],
                "accounts": [account for _, account, _ in prepared],
                "fingerprints": [value for _, _, value in prepared],
            },
        )


async def list_rows(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    *,
    after: tuple[str, int] | None,
    limit: int,
) -> list[PreviewRow]:
    row, movement, attempt = ImportRow, ImportMovement, ImportAttempt
    statement = select(row).where(row.user_id == user_id, row.attempt_id == attempt_id)
    if after is not None:
        statement = statement.where(tuple_(row.sheet_name, row.row_number) > after)
    rows = (
        await session.scalars(
            statement.order_by(row.sheet_name, row.row_number).limit(limit)
        )
    ).all()
    if not rows:
        return []
    proposed = attempt.preview_plan["movements"][func.cast(movement.id, String)]
    effect = attempt.preview_plan["financial_effects"][func.cast(movement.id, String)]
    decision = attempt.preview_plan["financial_decisions"][
        func.cast(movement.id, String)
    ]
    review_required = attempt.preview_plan["financial_review_required"][
        func.cast(movement.id, String)
    ].as_boolean()
    movements = (
        await session.execute(
            select(movement, proposed, effect, decision, review_required)
            .join(attempt, and_(attempt.user_id == user_id, attempt.id == attempt_id))
            .where(
                movement.user_id == user_id,
                movement.attempt_id == attempt_id,
                movement.row_id.in_([item.id for item in rows]),
            )
            .order_by(movement.side.desc())
        )
    ).tuples()
    by_row: dict[UUID, list[PreviewMovement]] = {item.id: [] for item in rows}
    for item, proposal, financial_effect, financial_decision, needs_review in movements:
        if isinstance(proposal, dict):
            warning = CLASSIFICATION_WARNINGS.get(
                proposal.get("classification_warning", "")
            )
            if warning is not None:
                proposal["warnings"] = [
                    *proposal["warnings"],
                    warning.model_copy(
                        update={
                            "sheet": proposal["sheet"],
                            "row": proposal["row"],
                            "side": item.side if item.side != "single" else None,
                        }
                    ),
                ]
            proposal = {
                **proposal,
                "financial_effect": financial_effect,
                "financial_decision": financial_decision,
                "financial_review_required": bool(needs_review),
            }
        assert item.occurred_on is not None and item.amount is not None
        by_row[item.row_id].append(
            PreviewMovement(
                movement_id=item.id,
                mapping_id=item.mapping_id,
                side=item.side,
                account_id=item.account_id,
                occurred_on=item.occurred_on,
                amount=item.amount,
                proposal=MovementProposal.model_validate(proposal)
                if proposal
                else None,
            )
        )
    return [
        PreviewRow(
            sheet=cast("SheetName", item.sheet_name),
            row_number=item.row_number,
            source_values=cast(
                dict[str, JsonValue],
                item.source_values or (item.raw_payload or {}).get("fields", {}),
            ),
            errors=[
                Diagnostic.model_validate(issue) for issue in item.validation_errors
            ],
            warnings=[
                Diagnostic.model_validate(issue)
                for issue in cast(
                    list[object], (item.raw_payload or {}).get("warnings", [])
                )
            ],
            movements=by_row[item.id],
        )
        for item in rows
    ]


async def plan_values(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    *values: ColumnElement[object],
) -> Sequence[object]:
    result = await session.execute(
        select(*values).where(
            ImportAttempt.user_id == user_id, ImportAttempt.id == attempt_id
        )
    )
    return tuple(result.one())


def plan_array_page(
    array: ColumnElement[object], start: int, limit: int
) -> ColumnElement[object]:
    return func.jsonb_path_query_array(
        array, func.cast(literal(f"$[{start} to {start + limit - 1}]"), JSONPATH)
    )


async def read_observations(
    session: AsyncSession,
    user_id: UUID,
    refs: dict[UUID, bool],
) -> list[MatchObservation]:
    row, movement, attempt = ImportRow, ImportMovement, ImportAttempt
    mapping = ImportAccountMapping
    statement = (
        select(
            movement.id,
            movement.attempt_id,
            row.sheet_name,
            row.row_number,
            movement.side,
            mapping.source_account_name,
            attempt.excel_date_system,
            row.source_values,
        )
        .join(row, and_(row.user_id == user_id, row.id == movement.row_id))
        .join(
            mapping, and_(mapping.user_id == user_id, mapping.id == movement.mapping_id)
        )
        .join(
            attempt,
            and_(
                attempt.user_id == user_id,
                attempt.id == movement.attempt_id,
                attempt.status == "accepted",
            ),
        )
        .where(movement.user_id == user_id, movement.id.in_(refs))
    )
    records = {
        identity: MatchObservation.model_validate(
            {
                "observation_id": identity,
                "attempt_id": attempt_id,
                "sheet": sheet,
                "row_number": number,
                "side": side,
                "source_account_name": name,
                "excel_date_system": date_system,
                "source_values": source,
                "cancelled": refs[identity],
            }
        )
        for identity, attempt_id, sheet, number, side, name, date_system, source in (
            await session.execute(statement)
        ).tuples()
    }
    return [records[identity] for identity in refs]
