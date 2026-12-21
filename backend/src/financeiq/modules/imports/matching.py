"""Identify repeats without electing a financial operation for the user."""

import asyncio
import json
from collections import defaultdict
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass
from hashlib import sha256
from itertools import batched
from typing import Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from financeiq.modules.imports.deadline import (
    limit_preview_database_wait,
    remaining_preview_time,
)
from financeiq.modules.imports.mappings import (
    AccountMappingSelection,
    validate_account_mappings,
)
from financeiq.modules.imports.matching_repository import (
    SOURCE_CODE,
    MovementKey,
    SourceObservation,
    load_matching_movements,
    stream_historical_matches,
)
from financeiq.modules.imports.matching_repository import (
    MatchingUnavailable as MatchingUnavailable,
)
from financeiq.modules.imports.matching_repository import (
    find_repeated_workbook as find_repeated_workbook,
)
from financeiq.modules.imports.xlsx_supervisor import ParseFailure, ParseWorkerError
from financeiq.shared.money import format_money

FINGERPRINT_VERSION = "money_manager_match_v1"
_KEYS_PER_QUERY = 512


def fingerprint_movement(key: MovementKey, source_comment: str) -> bytes:
    """Encode already validated source fields in the money_manager_match_v1 order."""
    data = [
        FINGERPRINT_VERSION,
        SOURCE_CODE,
        str(key.account_id),
        key.occurred_on.isoformat(),
        format_money(key.amount),
        "RUB",
        source_comment,
    ]
    return sha256(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).digest()


def matches_observation(
    source_comment: str,
    fingerprint: bytes,
    historical_comment: str,
    historical_version: str,
    historical_fingerprint: bytes | None,
) -> bool:
    """Compare observations whose source and movement keys already agree."""
    return source_comment == historical_comment and (
        historical_version != FINGERPRINT_VERSION
        or historical_fingerprint == fingerprint
    )


@dataclass(frozen=True, slots=True)
class PreparedMovement:
    id: UUID
    mapping_id: UUID
    sheet_name: str
    row_number: int
    side: str
    source_comment: str
    fingerprint: bytes


@dataclass(frozen=True, slots=True)
class FactMatch:
    id: UUID
    revision: int
    cancellation_id: UUID | None
    observations: tuple[SourceObservation, ...]


@dataclass(frozen=True, slots=True)
class MovementMatchGroup:
    key: MovementKey
    movements: tuple[PreparedMovement, ...]
    candidates: tuple[FactMatch, ...]
    cancelled_facts: tuple[FactMatch, ...]
    exact_candidate_ids_by_comment: dict[str, tuple[UUID, ...]]
    proposal: Literal["insert", "pending"]


@dataclass(frozen=True, slots=True)
class WorkbookMatches:
    account_ids_by_source_name: dict[str, UUID]
    groups: tuple[MovementMatchGroup, ...]
    fingerprint_version: str


@dataclass(slots=True)
class _FactHistory:
    revision: int
    cancellation_id: UUID | None
    observations: list[SourceObservation]


def _match_group(
    key: MovementKey,
    movements: list[PreparedMovement],
    history: dict[UUID, _FactHistory],
) -> MovementMatchGroup:
    fingerprints = {
        movement.source_comment: movement.fingerprint for movement in movements
    }
    exact_ids: dict[str, list[UUID]] = defaultdict(list)
    candidates = []
    cancelled_facts = []
    for identity, fact in sorted(history.items()):
        observations = tuple(sorted(fact.observations, key=lambda source: source.id))
        match = FactMatch(identity, fact.revision, fact.cancellation_id, observations)
        if fact.cancellation_id is not None:
            cancelled_facts.append(match)
            continue
        candidates.append(match)
        exact_comments = set()
        for observation in observations:
            comment = observation.source_comment
            fingerprint = fingerprints.get(comment)
            if (
                not observation.cancelled
                and fingerprint is not None
                and matches_observation(
                    comment,
                    fingerprint,
                    observation.source_comment,
                    observation.fingerprint_version,
                    observation.fingerprint,
                )
            ):
                exact_comments.add(comment)
        for comment in sorted(exact_comments):
            exact_ids[comment].append(identity)
    return MovementMatchGroup(
        key,
        tuple(movements),
        tuple(candidates),
        tuple(cancelled_facts),
        {comment: tuple(exact_ids[comment]) for comment in sorted(exact_ids)},
        "pending" if len(movements) > 1 or candidates or cancelled_facts else "insert",
    )


async def _build_matches(
    session: AsyncSession,
    user_id: UUID,
    attempt_id: UUID,
    selections: Sequence[AccountMappingSelection],
    deadline: float,
) -> WorkbookMatches:
    await limit_preview_database_wait(session, deadline)
    staged = await load_matching_movements(
        session, user_id=user_id, attempt_id=attempt_id
    )
    await limit_preview_database_wait(session, deadline)
    accounts = await validate_account_mappings(
        session,
        user_id=user_id,
        required_source_names={movement.source_account_name for movement in staged},
        selections=selections,
    )
    groups: dict[MovementKey, list[PreparedMovement]] = defaultdict(list)
    for movement in staged:
        key = MovementKey(
            accounts[movement.source_account_name],
            movement.occurred_on,
            movement.amount,
        )
        groups[key].append(
            PreparedMovement(
                movement.id,
                movement.mapping_id,
                movement.sheet_name,
                movement.row_number,
                movement.side,
                movement.source_comment,
                fingerprint_movement(key, movement.source_comment),
            )
        )

    matched_groups = []
    for keys in batched(sorted(groups), _KEYS_PER_QUERY, strict=False):
        await limit_preview_database_wait(session, deadline)
        history: dict[MovementKey, dict[UUID, _FactHistory]] = defaultdict(dict)
        async with aclosing(
            stream_historical_matches(session, user_id=user_id, keys=keys)
        ) as records:
            async for record in records:
                remaining_preview_time(deadline)
                facts = history[record.key]
                fact = facts.get(record.fact_id)
                if fact is None:
                    fact = _FactHistory(record.revision, record.cancellation_id, [])
                    facts[record.fact_id] = fact
                fact.observations.append(record.observation)
        for key in keys:
            remaining_preview_time(deadline)
            matched_groups.append(_match_group(key, groups[key], history[key]))
    remaining_preview_time(deadline)
    return WorkbookMatches(
        dict(sorted(accounts.items())), tuple(matched_groups), FINGERPRINT_VERSION
    )


async def match_staged_movements(
    session: AsyncSession,
    *,
    user_id: UUID,
    attempt_id: UUID,
    selections: Sequence[AccountMappingSelection],
    deadline: float,
) -> WorkbookMatches:
    """Read inside the caller's preview snapshot or locked financial transaction."""
    timer = asyncio.timeout(remaining_preview_time(deadline))
    try:
        async with timer:
            return await _build_matches(
                session, user_id, attempt_id, selections, deadline
            )
    except TimeoutError:
        if not timer.expired():
            raise
        raise ParseWorkerError(ParseFailure.TIMEOUT) from None
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) not in ("57014", "55P03"):
            raise
        raise ParseWorkerError(ParseFailure.TIMEOUT) from None
