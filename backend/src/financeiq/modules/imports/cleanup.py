"""Recover interrupted uploads and remove temporary import contents."""

import asyncio
import logging
from collections.abc import Callable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.db.errors import DatabaseError
from financeiq.db.session import session_scope, transaction
from financeiq.modules.imports.attempt_status import INTERRUPTED_ERROR_CODE
from financeiq.modules.imports.lifecycle_repository import (
    CleanupCandidate,
    cleanup_candidates,
    purge_attempt,
)
from financeiq.modules.imports.preview_repository import PreviewNotFound, lock_attempt
from financeiq.modules.imports.upload import ImportAdmission, WorkbookStorage

_logger = logging.getLogger(__name__)
_INTERVAL_SECONDS = 60


async def reject_interrupted_attempt(
    factory: Callable[[], AsyncSession], user_id: UUID, attempt_id: UUID, code: str
) -> None:
    """Best-effort recovery after the request has stopped its parser and rolled back."""
    try:
        async with (
            asyncio.timeout(2),
            session_scope(factory) as session,
            transaction(session),
        ):
            view = await lock_attempt(
                session, user_id, attempt_id, include_accepted_result=False
            )
            if view.record.status == "processing":
                view.record.status = "expired" if view.expired else "rejected"
                view.record.error_code = code
    except PreviewNotFound:
        # Admission itself may have rolled back before the attempt existed.
        return
    except DatabaseError, TimeoutError:
        _logger.error("import_cleanup_error")


async def _clean_attempt(
    factory: Callable[[], AsyncSession],
    admission: ImportAdmission,
    candidate: CleanupCandidate,
) -> None:
    _, attempt_id, user_id = candidate
    async with (
        asyncio.timeout(30),
        session_scope(factory) as session,
        transaction(session),
    ):
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        view = await lock_attempt(
            session, user_id, attempt_id, include_accepted_result=False
        )
        attempt = view.record
        if attempt.status == "accepted" or not attempt.content_present:
            return
        if attempt.status not in ("expired", "abandoned") and view.expired:
            attempt.status = "expired"
        if attempt.status in ("expired", "abandoned"):
            # The existing FK and deferred guards keep financial references
            # intact and reject an incomplete purge at commit.
            await purge_attempt(session, attempt)
        elif (
            attempt.status == "processing" and user_id not in admission.active_owners()
        ):
            attempt.status = "rejected"
            attempt.error_code = INTERRUPTED_ERROR_CODE


async def _candidates(
    factory: Callable[[], AsyncSession],
    admission: ImportAdmission,
    after: CleanupCandidate | None = None,
) -> list[CleanupCandidate]:
    async with (
        asyncio.timeout(30),
        session_scope(factory) as session,
        transaction(session, read_only_snapshot=True),
    ):
        return await cleanup_candidates(
            session, after=after, active_owners=admission.active_owners()
        )


async def clean_imports_once(
    factory: Callable[[], AsyncSession],
    admission: ImportAdmission,
    storage: WorkbookStorage,
) -> bool:
    """Drain discoverable work, moving past unsuccessful candidates until next pass."""
    try:
        complete = storage.cleanup_orphans()
    except OSError:
        complete = False

    after = None
    while page := await _candidates(factory, admission, after):
        for candidate in page:
            try:
                await _clean_attempt(factory, admission, candidate)
            except PreviewNotFound:
                continue
            except DatabaseError, TimeoutError:
                complete = False
        after = page[-1]
    return complete


async def run_import_cleanup(
    factory: Callable[[], AsyncSession],
    admission: ImportAdmission,
    storage: WorkbookStorage,
    ready: asyncio.Event,
) -> None:
    clock = asyncio.get_running_loop().time
    while True:
        next_run = clock() + _INTERVAL_SECONDS
        try:
            if not await clean_imports_once(factory, admission, storage):
                _logger.error("import_cleanup_error")
            elif not ready.is_set() and not await _candidates(factory, admission):
                ready.set()
        except Exception:
            _logger.error("import_cleanup_error")
        await asyncio.sleep(max(0, next_run - clock()))
