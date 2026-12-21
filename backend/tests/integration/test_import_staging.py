"""Verify Money Manager staging through the runtime role and current DB schema."""

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from financeiq.db.errors import DatabaseError
from financeiq.db.locks import lock_financial_owner
from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.imports import staging
from financeiq.modules.imports.mappings import AccountMappingSelection
from financeiq.modules.imports.matching import match_staged_movements
from financeiq.modules.imports.models import (
    ImportAccountMapping,
    ImportAttempt,
    ImportBatch,
    ImportMovement,
    ImportRow,
)
from financeiq.modules.imports.normalization import StagedRow, normalize_workbook_row
from financeiq.modules.imports.staging_repository import StagingConflict
from financeiq.modules.imports.upload import ReceivedWorkbook
from financeiq.modules.imports.xlsx_parser import parse_workbook
from financeiq.modules.imports.xlsx_supervisor import (
    ParseFailure,
    ParseWorkerError,
    parse_received_workbook,
)
from financeiq.modules.imports.xlsx_types import (
    IssueCode,
    ParserIssue,
    WorkbookEvent,
    WorkbookRow,
    WorkbookSummary,
)
from financeiq.modules.transactions.models import Transaction
from tests.support.money_manager_xlsx import build_workbook

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]
type WorkbookParser = Callable[
    ..., AbstractAsyncContextManager[AsyncIterator[WorkbookEvent]]
]


@pytest.fixture(autouse=True)
def local_parser_on_windows(monkeypatch: pytest.MonkeyPatch) -> WorkbookParser:
    if sys.platform == "linux":
        return parse_received_workbook

    @asynccontextmanager
    async def parse_locally(
        workbook: ReceivedWorkbook, *, deadline: float
    ) -> AsyncIterator[AsyncIterator[WorkbookEvent]]:
        async def events() -> AsyncIterator[WorkbookEvent]:
            for event in parse_workbook(workbook.path, today=date(2026, 10, 5)):
                yield event

        yield events()

    monkeypatch.setattr(staging, "parse_received_workbook", parse_locally)
    return parse_locally


async def new_attempt(
    engine: AsyncEngine, path: Path, case: str
) -> tuple[UUID, UUID, ReceivedWorkbook]:
    content = build_workbook(case)
    path.write_bytes(content)
    workbook = ReceivedWorkbook(
        path, len(content), sha256(content).digest(), datetime.now(UTC)
    )
    owner, batch_id, attempt_id = uuid4(), uuid4(), uuid4()
    async with create_session_factory(engine)() as session, transaction(session):
        await session.execute(
            text(
                "INSERT INTO users (id,email,password_hash,timezone) "
                "VALUES (:id,:email,'synthetic','UTC')"
            ),
            {"id": owner, "email": f"{owner}@example.test"},
        )
        session.add(
            ImportBatch(
                id=batch_id,
                user_id=owner,
                source_code="money_manager",
                format_code="money_manager_xlsx_v1",
                file_sha256=workbook.file_sha256,
                byte_size=workbook.byte_size,
            )
        )
        await session.flush()
        session.add(
            ImportAttempt(
                id=attempt_id,
                user_id=owner,
                batch_id=batch_id,
                attempt_number=1,
                received_at=workbook.received_at,
                expires_at=workbook.received_at + timedelta(days=1),
                parser_version="test",
            )
        )
    return owner, attempt_id, workbook


@pytest.mark.parametrize(
    ("case", "date_system", "excel_serial"),
    [
        ("approved", "1900", "46298.98958333333"),
        ("date_system_1904", "1904", "44836.98958333333"),
    ],
)
async def test_stages_source_records_with_exact_money_and_provenance(
    financial_engine: AsyncEngine,
    tmp_path: Path,
    case: str,
    date_system: str,
    excel_serial: str,
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", case
    )
    sessions = create_session_factory(financial_engine)
    summary = await staging.stage_workbook(
        sessions,
        workbook,
        user_id=owner,
        attempt_id=attempt_id,
        deadline=monotonic() + 30,
    )
    assert summary == WorkbookSummary(source_rows=6, movements=7, blocked=False)
    async with sessions() as session, transaction(session):
        attempt = await session.get_one(ImportAttempt, attempt_id)
        assert attempt.excel_date_system == date_system
        assert (attempt.source_row_count, attempt.movement_count) == (6, 7)
        assert attempt.status == "processing" and attempt.preview_digest is None

        source_row = await session.scalar(
            select(ImportRow).where(
                ImportRow.sheet_name == "Расходы", ImportRow.row_number == 4
            )
        )
        assert source_row is not None
        values = source_row.source_values
        assert values is not None and source_row.raw_payload is None
        assert values["format_code"] == "money_manager_xlsx_v1"
        assert values["excel_date_serial"] == excel_serial
        assert values["account"] == "Демо: основной"
        assert values["tags"] is None
        assert values["amount"] == "200.25" and values["currency"] == "RUB"
        assert (
            values["operation_amount"] is None and values["operation_currency"] is None
        )
        movement = await session.scalar(
            select(ImportMovement).where(ImportMovement.row_id == source_row.id)
        )
        assert movement is not None
        assert movement.occurred_on == date(2026, 10, 3)
        assert movement.amount == Decimal("-200.25")
        assert movement.source_comment == values["comment"]

        movements = (await session.scalars(select(ImportMovement))).all()
        assert len(movements) == 7
        assert all(
            row.account_id is None
            and row.decision == "pending"
            and row.result_transaction_id is None
            and row.fingerprint is None
            for row in movements
        )
        mappings = (await session.scalars(select(ImportAccountMapping))).all()
        assert len(mappings) == 2 and all(row.account_id is None for row in mappings)
        assert await session.scalar(select(func.count()).select_from(Transaction)) == 0


async def test_staging_preserves_exact_text_and_optional_currency_pair(
    financial_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", "exact_provenance"
    )
    sessions = create_session_factory(financial_engine)
    await staging.stage_workbook(
        sessions,
        workbook,
        user_id=owner,
        attempt_id=attempt_id,
        deadline=monotonic() + 30,
    )
    async with sessions() as session, transaction(session):
        stored = (
            await session.execute(
                select(
                    ImportRow.source_values,
                    ImportMovement.amount,
                    ImportMovement.source_comment,
                    ImportAccountMapping.source_account_name,
                )
                .join(ImportMovement, ImportMovement.row_id == ImportRow.id)
                .join(
                    ImportAccountMapping,
                    ImportAccountMapping.id == ImportMovement.mapping_id,
                )
                .where(ImportRow.sheet_name == "Расходы", ImportRow.row_number == 4)
            )
        ).one()
        values, amount, comment, account = stored
        assert values is not None
        assert values["category"] == " Покупки "
        assert values["account"] == account == " Демо: основной "
        assert values["tags"] == " тег 1;тег 2 "
        assert values["comment"] == comment == " Cafe\u0301\n== "
        assert values["amount"] == values["operation_amount"] == "9999999999999999.99"
        assert values["currency"] == values["operation_currency"] == "RUB"
        assert amount == Decimal("-9999999999999999.99")
        assert (
            await session.scalar(select(func.count()).select_from(ImportAccountMapping))
            == 3
        )


@pytest.mark.parametrize(
    ("case", "count", "errors"),
    [
        ("unequal_transfer", 7, []),
        ("invalid_transfer_side", 5, ["incoming"]),
        ("multiple_row_errors", 5, ["outgoing", "incoming"]),
    ],
)
async def test_transfer_diagnostics_preserve_whole_source_row(
    financial_engine: AsyncEngine,
    tmp_path: Path,
    case: str,
    count: int,
    errors: list[str],
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", case
    )
    sessions = create_session_factory(financial_engine)
    summary = await staging.stage_workbook(
        sessions,
        workbook,
        user_id=owner,
        attempt_id=attempt_id,
        deadline=monotonic() + 30,
    )
    assert summary == WorkbookSummary(
        source_rows=6, movements=count, blocked=bool(errors)
    )
    async with sessions() as session, transaction(session):
        row = await session.scalar(
            select(ImportRow).where(ImportRow.sheet_name == "Переводы")
        )
        assert row is not None and row.row_number == 3 and row.raw_payload is not None
        movements = (
            await session.scalars(
                select(ImportMovement).where(ImportMovement.row_id == row.id)
            )
        ).all()
        if errors:
            assert row.source_values is None and not movements
            fields = row.raw_payload["fields"]
            assert isinstance(fields, dict) and fields["Валюта входящего счета"] in (
                "USD",
                "EUR",
            )
            for problem, side in zip(row.validation_errors, errors, strict=True):
                assert isinstance(problem, dict)
                assert (problem["code"], problem["side"]) == (
                    "unsupported_currency",
                    side,
                )
                assert problem["field"] and problem["reason"] and problem["action"]
                assert (problem["sheet"], problem["row"]) == ("Переводы", 3)
        else:
            assert row.validation_errors == [] and row.source_values is not None
            warnings = row.raw_payload["warnings"]
            assert isinstance(warnings, list) and [
                item["code"] for item in warnings
            ] == ["unequal_transfer"]
            assert {item.side: item.amount for item in movements} == {
                "outgoing": Decimal("-1000.00"),
                "incoming": Decimal("999.99"),
            }


@pytest.mark.parametrize(
    "case", ["empty_workbook", "late_invalid_headers", "sparse_row"]
)
async def test_only_complete_workbooks_get_final_counts(
    financial_engine: AsyncEngine, tmp_path: Path, case: str
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", case
    )
    sessions = create_session_factory(financial_engine)
    result = await staging.stage_workbook(
        sessions,
        workbook,
        user_id=owner,
        attempt_id=attempt_id,
        deadline=monotonic() + 30,
    )
    async with sessions() as session, transaction(session):
        attempt = await session.get_one(ImportAttempt, attempt_id)
        rows = (await session.scalars(select(ImportRow.row_number))).all()
        if case == "late_invalid_headers":
            assert result == ParserIssue(code=IssueCode.HEADERS, sheet="Переводы")
            assert len(rows) == 5
            assert (
                attempt.status == "rejected" and attempt.error_code == "invalid_headers"
            )
            assert (attempt.source_row_count, attempt.movement_count) == (None, None)
        elif case == "empty_workbook":
            assert result == WorkbookSummary(
                source_rows=0,
                movements=0,
                blocked=True,
                issue=ParserIssue(code=IssueCode.EMPTY),
            )
            assert not rows and (attempt.source_row_count, attempt.movement_count) == (
                0,
                0,
            )
        else:
            assert result == WorkbookSummary(source_rows=1, movements=2, blocked=False)
            assert rows == [10005]


async def test_attempt_is_bound_to_owner_and_workbook_and_staged_once(
    financial_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "ours.xlsx", "approved"
    )
    foreign, foreign_id, _ = await new_attempt(
        financial_engine, tmp_path / "theirs.xlsx", "empty_workbook"
    )
    sessions = create_session_factory(financial_engine)
    for user_id, target, upload in (
        (foreign, attempt_id, workbook),
        (owner, uuid4(), workbook),
        (owner, attempt_id, replace(workbook, byte_size=workbook.byte_size + 1)),
        (owner, attempt_id, replace(workbook, file_sha256=bytes(32))),
    ):
        with pytest.raises(StagingConflict):
            await staging.stage_workbook(
                sessions,
                upload,
                user_id=user_id,
                attempt_id=target,
                deadline=monotonic() + 30,
            )
    async with sessions() as session, transaction(session):
        assert await session.scalar(select(func.count()).select_from(ImportRow)) == 0

    await staging.stage_workbook(
        sessions,
        workbook,
        user_id=owner,
        attempt_id=attempt_id,
        deadline=monotonic() + 30,
    )
    with pytest.raises(StagingConflict):
        await staging.stage_workbook(
            sessions,
            workbook,
            user_id=owner,
            attempt_id=attempt_id,
            deadline=monotonic() + 30,
        )
    async with sessions() as session, transaction(session):
        assert await session.scalar(select(func.count()).select_from(ImportRow)) == 6
        assert (
            await session.get_one(ImportAttempt, foreign_id)
        ).excel_date_system is None


async def test_failed_movement_insert_rolls_back_its_entire_chunk(
    financial_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", "approved"
    )

    def duplicate_side(row: WorkbookRow) -> StagedRow:
        normalized = normalize_workbook_row(row)
        if row.sheet == "Переводы":
            return replace(normalized, movements=(normalized.movements[0],) * 2)
        return normalized

    monkeypatch.setattr(staging, "_ROWS_PER_WRITE", 1)
    monkeypatch.setattr(staging, "normalize_workbook_row", duplicate_side)
    sessions = create_session_factory(financial_engine)
    with pytest.raises(DatabaseError):
        await staging.stage_workbook(
            sessions,
            workbook,
            user_id=owner,
            attempt_id=attempt_id,
            deadline=monotonic() + 30,
        )
    async with sessions() as session, transaction(session):
        attempt = await session.get_one(ImportAttempt, attempt_id)
        assert attempt.status == "processing" and attempt.source_row_count is None
        assert await session.scalar(select(func.count()).select_from(ImportRow)) == 5
        assert (
            await session.scalar(select(func.count()).select_from(ImportMovement)) == 5
        )
        assert (
            await session.scalar(select(func.count()).select_from(ImportAccountMapping))
            == 1
        )
        assert await session.scalar(select(func.count()).select_from(Transaction)) == 0


async def test_lock_wait_uses_the_workbook_deadline(
    financial_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", "approved"
    )
    sessions = create_session_factory(financial_engine)
    async with sessions() as blocker, transaction(blocker):
        await lock_financial_owner(blocker, owner)
        with pytest.raises(ParseWorkerError) as timeout:
            await asyncio.wait_for(
                staging.stage_workbook(
                    sessions,
                    workbook,
                    user_id=owner,
                    attempt_id=attempt_id,
                    deadline=monotonic() + 0.5,
                ),
                timeout=3,
            )
        assert timeout.value.reason == ParseFailure.TIMEOUT
    async with sessions() as session, transaction(session):
        attempt = await session.get_one(ImportAttempt, attempt_id)
        assert attempt.status == "processing" and attempt.excel_date_system is None
        assert await session.scalar(select(func.count()).select_from(ImportRow)) == 0


async def test_cancelled_staging_keeps_only_committed_prefix(
    financial_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_parser_on_windows: WorkbookParser,
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", "approved"
    )
    committed = asyncio.Event()
    pause = asyncio.Event()

    @asynccontextmanager
    async def pause_after_row(
        upload: ReceivedWorkbook, *, deadline: float
    ) -> AsyncIterator[AsyncIterator[WorkbookEvent]]:
        async with local_parser_on_windows(upload, deadline=deadline) as source:

            async def events() -> AsyncIterator[WorkbookEvent]:
                async for event in source:
                    yield event
                    if isinstance(event, WorkbookRow):
                        committed.set()
                        await pause.wait()

            yield events()

    monkeypatch.setattr(staging, "_ROWS_PER_WRITE", 1)
    monkeypatch.setattr(staging, "parse_received_workbook", pause_after_row)
    sessions = create_session_factory(financial_engine)
    task = asyncio.create_task(
        staging.stage_workbook(
            sessions,
            workbook,
            user_id=owner,
            attempt_id=attempt_id,
            deadline=monotonic() + 30,
        )
    )
    try:
        await asyncio.wait_for(committed.wait(), timeout=10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with sessions() as session, transaction(session):
        attempt = await session.get_one(ImportAttempt, attempt_id)
        assert attempt.status == "processing"
        assert (attempt.source_row_count, attempt.movement_count) == (None, None)
        assert await session.scalar(select(func.count()).select_from(ImportRow)) == 1
        assert (
            await session.scalar(select(func.count()).select_from(ImportMovement)) == 1
        )
        assert await session.scalar(select(func.count()).select_from(Transaction)) == 0


async def test_full_workbook_of_transfers(
    financial_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner, attempt_id, workbook = await new_attempt(
        financial_engine, tmp_path / "source.xlsx", "movement_count_limit"
    )
    sessions = create_session_factory(financial_engine)
    async with sessions() as session, transaction(session):
        account_ids = (uuid4(), uuid4())
        await session.execute(
            text(
                "INSERT INTO accounts(id,user_id,name,currency_code) "
                "VALUES (:id,:owner,:name,'RUB')"
            ),
            [
                {"id": account_id, "owner": owner, "name": f"Test {index}"}
                for index, account_id in enumerate(account_ids)
            ],
        )
    deadline = monotonic() + 30
    summary = await staging.stage_workbook(
        sessions,
        workbook,
        user_id=owner,
        attempt_id=attempt_id,
        deadline=deadline,
    )
    assert summary == WorkbookSummary(
        source_rows=10_000, movements=20_000, blocked=False
    )
    async with sessions() as session, transaction(session, read_only_snapshot=True):
        attempt = await session.get_one(ImportAttempt, attempt_id)
        assert (attempt.source_row_count, attempt.movement_count) == (10_000, 20_000)
        accounts = (
            await session.scalars(
                select(ImportAccountMapping.source_account_name).order_by(
                    ImportAccountMapping.source_account_name
                )
            )
        ).all()
        matches = await match_staged_movements(
            session,
            user_id=owner,
            attempt_id=attempt_id,
            selections=[
                AccountMappingSelection(name, identity)
                for name, identity in zip(accounts, account_ids, strict=True)
            ],
            deadline=deadline,
        )
        assert monotonic() < deadline
        assert len(matches.groups) == 2
        assert all(group.proposal == "pending" for group in matches.groups)
        assert [len(group.movements) for group in matches.groups] == [10_000, 10_000]
        assert {
            movement.side for group in matches.groups for movement in group.movements
        } == {"outgoing", "incoming"}
        assert await session.scalar(select(func.count()).select_from(Transaction)) == 0
