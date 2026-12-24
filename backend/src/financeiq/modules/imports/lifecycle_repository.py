"""Persistence for recovery and disposal of unaccepted import content."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.imports.models import (
    ImportAccountMapping,
    ImportAttempt,
    ImportMovement,
    ImportRow,
)

type CleanupCandidate = tuple[datetime, UUID, UUID]


async def cleanup_candidates(
    session: AsyncSession,
    *,
    after: CleanupCandidate | None,
    active_owners: frozenset[UUID],
) -> list[CleanupCandidate]:
    attempt = ImportAttempt
    statement = select(attempt.expires_at, attempt.id, attempt.user_id).where(
        attempt.content_present,
        attempt.status != "accepted",
        or_(
            attempt.expires_at <= func.statement_timestamp(),
            attempt.status.in_(("expired", "abandoned")),
            (attempt.status == "processing") & attempt.user_id.not_in(active_owners),
        ),
    )
    if after is not None:
        statement = statement.where(
            tuple_(attempt.expires_at, attempt.id) > (after[0], after[1])
        )
    rows = await session.execute(
        statement.order_by(attempt.expires_at, attempt.id).limit(32)
    )
    return [(expiry, identity, user) for expiry, identity, user in rows]


async def purge_attempt(session: AsyncSession, attempt: ImportAttempt) -> None:
    """Dispose of a locked terminal attempt in the caller's transaction."""
    if not attempt.content_present:
        return
    # The child guards require the terminal status before the first DELETE.
    await session.flush()
    for model in (ImportMovement, ImportRow, ImportAccountMapping):
        await session.execute(
            delete(model).where(
                model.user_id == attempt.user_id, model.attempt_id == attempt.id
            )
        )
    attempt.content_present = False
    attempt.content_purged_at = await session.scalar(select(func.clock_timestamp()))
    attempt.preview_plan = None
    attempt.preview_digest = None
    attempt.excel_date_system = None
    await session.flush()
