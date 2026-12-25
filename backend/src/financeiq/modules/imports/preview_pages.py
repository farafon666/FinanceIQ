"""Paginate immutable projections within one published preview version."""

from typing import Annotated, cast
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.api.pagination import ScopedCursor, cursor_scope, read_list_cursor
from financeiq.db.session import transaction
from financeiq.modules.imports.models import ImportAttempt
from financeiq.modules.imports.preview import build_response
from financeiq.modules.imports.preview_repository import (
    PreviewConflict,
    PreviewNotFound,
    list_mappings,
    list_rows,
    plan_array_page,
    plan_values,
    read_attempt,
    read_observations,
)
from financeiq.modules.imports.preview_schemas import (
    Diagnostic,
    MappingItem,
    MatchCandidate,
    MatchObservation,
    Preview,
    PreviewPage,
    PreviewRow,
)
from financeiq.modules.imports.xlsx_types import SheetName


class _MappingCursor(ScopedCursor):
    id: UUID


class _RowCursor(ScopedCursor):
    sheet: SheetName
    row: Annotated[int, Field(ge=3, le=1_048_576)]


class _PositionCursor(ScopedCursor):
    offset: Annotated[int, Field(ge=1, le=2_147_483_500)]


class _ObservationRef(BaseModel):
    id: UUID
    cancelled: bool


async def _visible_preview(
    session: AsyncSession, user_id: UUID, attempt_id: UUID
) -> Preview:
    preview = build_response(await read_attempt(session, user_id, attempt_id))
    if preview.status not in ("preview", "rejected"):
        raise PreviewConflict("preview_unavailable")
    return preview


async def preview_mappings(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    cursor: str | None,
    limit: int,
) -> PreviewPage[MappingItem]:
    async with transaction(session, read_only_snapshot=True):
        preview = await _visible_preview(session, user_id, attempt_id)
        scope = cursor_scope(
            str(user_id), str(attempt_id), preview.preview_version, "mappings"
        )
        previous = read_list_cursor(cursor, _MappingCursor, scope)
        items = await list_mappings(
            session,
            user_id,
            attempt_id,
            after=previous.id if previous else None,
            limit=limit + 1,
        )
        return PreviewPage(
            items=items[:limit],
            preview_version=preview.preview_version,
            next_cursor=(
                _MappingCursor(scope=scope, id=items[limit - 1].mapping_id).encode()
                if len(items) > limit
                else None
            ),
        )


async def preview_rows(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    cursor: str | None,
    limit: int,
) -> PreviewPage[PreviewRow]:
    async with transaction(session, read_only_snapshot=True):
        preview = await _visible_preview(session, user_id, attempt_id)
        scope = cursor_scope(
            str(user_id), str(attempt_id), preview.preview_version, "rows"
        )
        previous = read_list_cursor(cursor, _RowCursor, scope)
        items = await list_rows(
            session,
            user_id,
            attempt_id,
            after=(previous.sheet, previous.row) if previous else None,
            limit=limit + 1,
        )
        next_cursor = None
        if len(items) > limit:
            last = items[limit - 1]
            next_cursor = _RowCursor(
                scope=scope, sheet=last.sheet, row=last.row_number
            ).encode()
        return PreviewPage(
            items=items[:limit],
            next_cursor=next_cursor,
            preview_version=preview.preview_version,
        )


async def preview_candidates(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    group_id: int,
    movement_id: UUID,
    cursor: str | None,
    limit: int,
) -> PreviewPage[MatchCandidate]:
    async with transaction(session, read_only_snapshot=True):
        preview = await _visible_preview(session, user_id, attempt_id)
        scope = cursor_scope(
            str(user_id),
            str(attempt_id),
            preview.preview_version,
            "candidates",
            group_id,
            str(movement_id),
        )
        previous = read_list_cursor(cursor, _PositionCursor, scope)
        offset = previous.offset if previous else 0
        plan = ImportAttempt.preview_plan
        movement = plan["movements"][str(movement_id)]
        group = plan["groups"][str(group_id)]
        raw_group, comment, raw_items = await plan_values(
            session,
            user_id,
            attempt_id,
            movement["match_group_id"].as_integer(),
            movement["comment"].as_string(),
            plan_array_page(group["candidates"], offset, limit + 1),
        )
        if raw_group != group_id or not isinstance(comment, str):
            raise PreviewNotFound()
        raw_page = cast(list[dict[str, object]], raw_items or [])
        if not raw_page and offset == 0:
            # Repeated movements with no historical facts still have a group.
            if (await plan_values(session, user_id, attempt_id, group["candidates"]))[
                0
            ] is None:
                raise PreviewNotFound()
        exact = group["exact"][comment]
        page = raw_page[:limit]
        exact_matches = (
            await plan_values(
                session,
                user_id,
                attempt_id,
                *(exact[str(item["fact_id"])].as_boolean() for item in page),
            )
            if page
            else ()
        )
        items = []
        for item, matched in zip(page, exact_matches, strict=True):
            if item["cancellation_id"] is not None:
                item["match"] = "cancelled"
                item["warning"] = Diagnostic(
                    code="cancelled_match",
                    reason="Совпавшая операция исключена из учёта при отмене импорта.",
                    action="Чтобы учесть движение заново, явно выберите добавление.",
                )
            else:
                item["match"] = "exact" if matched else "similar"
            items.append(MatchCandidate.model_validate(item))
        return PreviewPage(
            items=items,
            preview_version=preview.preview_version,
            next_cursor=(
                _PositionCursor(scope=scope, offset=offset + limit).encode()
                if len(raw_page) > limit
                else None
            ),
        )


async def preview_observations(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    group_id: int,
    fact_id: UUID,
    cursor: str | None,
    limit: int,
) -> PreviewPage[MatchObservation]:
    async with transaction(session, read_only_snapshot=True):
        preview = await _visible_preview(session, user_id, attempt_id)
        scope = cursor_scope(
            str(user_id),
            str(attempt_id),
            preview.preview_version,
            "observations",
            group_id,
            str(fact_id),
        )
        previous = read_list_cursor(cursor, _PositionCursor, scope)
        offset = previous.offset if previous else 0
        refs = ImportAttempt.preview_plan["groups"][str(group_id)]["observations"][
            str(fact_id)
        ]
        (raw_page,) = await plan_values(
            session,
            user_id,
            attempt_id,
            plan_array_page(refs, offset, limit + 1),
        )
        if raw_page is None:
            raise PreviewNotFound()
        page = cast(list[object], raw_page)
        selected = [_ObservationRef.model_validate(ref) for ref in page[:limit]]
        items = await read_observations(
            session, user_id, {ref.id: ref.cancelled for ref in selected}
        )
        return PreviewPage(
            items=items,
            preview_version=preview.preview_version,
            next_cursor=(
                _PositionCursor(scope=scope, offset=offset + limit).encode()
                if len(page) > limit
                else None
            ),
        )
