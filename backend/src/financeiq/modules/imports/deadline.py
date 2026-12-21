"""Use the caller's remaining preview budget for database waits."""

from math import ceil
from time import monotonic

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.imports.xlsx_supervisor import ParseFailure, ParseWorkerError


def remaining_preview_time(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ParseWorkerError(ParseFailure.TIMEOUT)
    return remaining


async def limit_preview_database_wait(session: AsyncSession, deadline: float) -> None:
    remaining = remaining_preview_time(deadline)
    await session.execute(
        text(
            "SELECT set_config('statement_timeout', :timeout, true), "
            "set_config('lock_timeout', :timeout, true)"
        ),
        {"timeout": f"{ceil(remaining * 1000)}ms"},
    )
