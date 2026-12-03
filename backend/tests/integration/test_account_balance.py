"""Calculate end-of-day account balances with the migrated runtime schema."""

from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal, localcontext
from typing import Self
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from financeiq.db.session import create_session_factory, transaction
from financeiq.modules.accounts import service as accounts
from financeiq.modules.accounts.repository import ConfirmedBalance
from financeiq.modules.auth.repository import update_user_timezone
from tests.support.financial import (
    Book,
    archive_account,
    book,
    cancel,
    classify,
    confirmation,
    linked_book,
    transfer,
)

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


async def _write_balance(
    engine: AsyncEngine,
    value: Book,
    day: date,
    amount: str,
    *,
    previous: ConfirmedBalance | None = None,
) -> ConfirmedBalance:
    async with create_session_factory(engine)() as session:
        return await accounts.write_balance_confirmation(
            session,
            user_id=value.owner,
            account_id=value.account,
            balance_date=day,
            request_id=uuid4(),
            balance=Decimal(amount),
            expected_confirmation_id=previous.confirmation_id if previous else None,
        )


async def _calculate(
    engine: AsyncEngine, value: Book, day: date
) -> accounts.CalculatedBalance:
    async with (
        create_session_factory(engine)() as session,
        transaction(session, read_only_snapshot=True),
    ):
        return await accounts.calculate_balance(
            session, user_id=value.owner, account_id=value.account, balance_date=day
        )


async def test_latest_anchor_and_signed_movements_on_the_inclusive_end_date(
    financial_engine: AsyncEngine,
) -> None:
    anchor_day = date(2020, 10, 1)
    target_day = date(2020, 10, 5)
    async with financial_engine.begin() as connection:
        value = await book(connection, occurred_on=anchor_day.isoformat())
        movements = await book(
            connection,
            ("0.10", "0.20", "-0.60"),
            owner=value.owner,
            account=value.account,
            occurred_on=target_day.isoformat(),
        )
        await linked_book(connection, movements)
        unclassified, refund, outgoing = movements.facts
        await classify(connection, movements, unclassified)
        await classify(
            connection,
            movements,
            refund,
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": value.facts[0]},
        )
        await transfer(connection, movements, outgoing, None)
        sibling = await book(
            connection, owner=value.owner, occurred_on=target_day.isoformat()
        )
        await book(
            connection,
            owner=value.owner,
            account=value.account,
            occurred_on="2020-10-06",
        )
        await confirmation(connection, value, start="2020-10-02", end="2020-10-03")
        await confirmation(connection, value, start="2020-10-03", end="2020-10-04")
        await confirmation(connection, value, start="2020-10-05", end="2020-10-05")

    async with financial_engine.begin() as connection:
        await archive_account(connection, value)

    await _write_balance(financial_engine, value, date(2020, 9, 30), "42.00")
    await _write_balance(financial_engine, value, date(2020, 10, 6), "80.00")
    await _write_balance(financial_engine, sibling, target_day, "1000.00")
    initial = await _write_balance(financial_engine, value, anchor_day, "0.00")

    result = await _calculate(financial_engine, value, target_day)
    assert result.balance_date == target_day
    assert result.anchor == initial
    assert result.amount == Decimal("-0.30")
    on_anchor_day = await _calculate(financial_engine, value, anchor_day)
    assert on_anchor_day.anchor == initial
    assert on_anchor_day.amount == initial.balance

    corrected = await _write_balance(
        financial_engine, value, anchor_day, "0.30", previous=initial
    )
    result = await _calculate(financial_engine, value, target_day)
    assert result.anchor == corrected
    assert result.amount == Decimal("0.00")


async def test_balance_requires_an_anchor_and_coverage_even_with_no_movements(
    financial_engine: AsyncEngine,
) -> None:
    target_day = date(2020, 10, 4)
    async with financial_engine.begin() as connection:
        value = await book(connection, occurred_on="2020-10-01")
        await confirmation(connection, value, start="2020-10-02", end="2020-10-02")
        await confirmation(connection, value, start="2020-10-04", end="2020-10-04")
    result = await _calculate(financial_engine, value, target_day)
    assert result.anchor is None
    assert result.amount is None

    anchor = await _write_balance(financial_engine, value, date(2020, 10, 1), "-1.23")
    result = await _calculate(financial_engine, value, target_day)
    assert result.anchor == anchor
    assert result.amount is None

    async with financial_engine.begin() as connection:
        await confirmation(connection, value, start="2020-10-03", end="2020-10-03")
    result = await _calculate(financial_engine, value, target_day)
    assert result.amount == anchor.balance


async def test_balance_can_exceed_the_range_of_a_stored_amount(
    financial_engine: AsyncEngine,
) -> None:
    target_day = date(2020, 10, 2)
    maximum = "9999999999999999.99"
    async with financial_engine.begin() as connection:
        value = await book(
            connection, (maximum, maximum), occurred_on=target_day.isoformat()
        )
        await confirmation(connection, value, start="2020-10-02", end="2020-10-02")
    await _write_balance(financial_engine, value, date(2020, 10, 1), maximum)
    with localcontext(prec=10):
        result = await _calculate(financial_engine, value, target_day)
    assert result.amount == Decimal("29999999999999999.97")


async def test_balance_uses_the_callers_snapshot_across_a_concurrent_cancellation(
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_day = date(2020, 10, 2)
    async with financial_engine.begin() as connection:
        value = await book(connection, ("0.20",), occurred_on=target_day.isoformat())
        await confirmation(connection, value, start="2020-10-02", end="2020-10-02")
    anchor = await _write_balance(financial_engine, value, date(2020, 10, 1), "0.10")
    read_coverage = accounts.history_coverage

    async def cancel_after_coverage(
        session: AsyncSession,
        *,
        user_id: UUID,
        account_id: UUID,
        bounds: accounts.HistoryRange,
    ) -> list[accounts.HistoryRange]:
        coverage = await read_coverage(
            session, user_id=user_id, account_id=account_id, bounds=bounds
        )
        async with financial_engine.begin() as connection:
            await cancel(connection, value)
        return coverage

    with monkeypatch.context() as patch:
        patch.setattr(accounts, "history_coverage", cancel_after_coverage)
        result = await _calculate(financial_engine, value, target_day)
        assert result.amount == Decimal("0.30")

    result = await _calculate(financial_engine, value, target_day)
    assert result.anchor == anchor
    assert result.amount is None

    async with financial_engine.begin() as connection:
        await confirmation(connection, value, start="2020-10-02", end="2020-10-02")
    result = await _calculate(financial_engine, value, target_day)
    assert result.amount == anchor.balance


async def test_balance_checks_scope_and_the_completed_day_in_the_current_profile_zone(
    financial_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_day = date(2020, 10, 1)
    async with financial_engine.begin() as connection:
        value = await book(connection, occurred_on=target_day.isoformat())
        stranger = await book(connection, occurred_on=target_day.isoformat())
    anchor = await _write_balance(financial_engine, value, target_day, "10.00")

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            assert tz == UTC
            return cls(2020, 10, 1, 21, tzinfo=UTC)

    monkeypatch.setattr(accounts, "datetime", FrozenDatetime)
    with pytest.raises(accounts.InvalidBalanceDate):
        await _calculate(financial_engine, value, target_day)

    sessions = create_session_factory(financial_engine)
    for account_id in (value.account, uuid4()):
        with pytest.raises(accounts.AccountNotFound):
            async with (
                sessions() as session,
                transaction(session, read_only_snapshot=True),
            ):
                await accounts.calculate_balance(
                    session,
                    user_id=stranger.owner,
                    account_id=account_id,
                    balance_date=target_day,
                )

    async with sessions() as session, transaction(session):
        await update_user_timezone(session, value.owner, "Europe/Saratov")
    result = await _calculate(financial_engine, value, target_day)
    assert result.anchor == anchor
    assert result.amount == anchor.balance
