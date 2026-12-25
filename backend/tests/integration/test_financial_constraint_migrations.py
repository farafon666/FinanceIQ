"""Financial migration preflights, ACL and data-preserving downgrades."""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from financeiq.core.config import MigrationSettings, Settings
from financeiq.db.session import create_engine, create_migration_engine
from tests.support.financial import (
    Book,
    accept_book,
    action,
    archive_account,
    book,
    cancel,
    classify,
    confirm_transfers_in_one_action,
    confirmation,
    item,
    linked_book,
    refund_parameters,
    transfer,
    transfer_change_parameters,
    write_transfer_link,
)
from tests.support.financial import (
    snapshot as transaction_snapshot,
)
from tests.support.postgres import REVISION_0006_TABLES, TestPostgres

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def constraint_postgres() -> Iterator[TestPostgres]:
    with TestPostgres() as database:
        yield database


@pytest.fixture
def constraint_database(constraint_postgres: TestPostgres) -> Iterator[TestPostgres]:
    database = constraint_postgres
    assert database.alembic("upgrade", "head").returncode == 0
    try:
        yield database
    finally:
        # These tables are present even when the test leaves a historical revision.
        database.psql(
            "TRUNCATE "
            + ",".join("public." + name for name in sorted(REVISION_0006_TABLES))
        )
        assert database.alembic("upgrade", "head").returncode == 0


def command[T](
    database: TestPostgres,
    operation: Callable[[AsyncConnection], Awaitable[T]],
    *,
    runtime: bool = False,
) -> T:
    async def run() -> T:
        if runtime:
            engine = create_engine(
                Settings(
                    app_env="test",
                    database_url=database.url("financeiq_runtime", sqlalchemy=True),
                )
            )
        else:
            engine = create_migration_engine(
                MigrationSettings(
                    migration_database_url=database.url(
                        "financeiq_migrator", sqlalchemy=True
                    )
                )
            )
        try:
            async with engine.begin() as connection:
                return await operation(connection)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def query(database: TestPostgres, sql: str) -> list[asyncpg.Record]:
    async def run() -> list[asyncpg.Record]:
        connection = await asyncpg.connect(database.url("financeiq_migrator"))
        try:
            return await connection.fetch(sql)
        finally:
            await connection.close()

    return asyncio.run(run())


def snapshot(database: TestPostgres) -> dict[str, list[asyncpg.Record]]:
    return {
        name: query(database, f"SELECT to_jsonb(t) FROM public.{name} t ORDER BY id")
        for name in sorted(REVISION_0006_TABLES)
    }


def test_financial_indexes_roundtrip_preserves_history(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    result = database.alembic("downgrade", "0008")
    assert result.returncode == 0, result.stderr
    assert database.alembic("current").stdout.strip() == "0008"

    async def seed(connection: AsyncConnection) -> None:
        original = await book(connection, ("-100.00", "-100.00"))
        await linked_book(connection, original)
        cancelled = await book(
            connection, owner=original.owner, account=original.account
        )
        await cancel(connection, cancelled)

    command(database, seed)
    data = snapshot(database)
    index_sql = "SELECT tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY indexname"
    previous_indexes = query(database, index_sql)
    for direction, target in (
        ("upgrade", "0009"),
        ("downgrade", "0008"),
        ("upgrade", "0009"),
    ):
        result = database.alembic(direction, target)
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == data
        indexes = query(database, index_sql)
        if target == "0008":
            assert indexes == previous_indexes
        else:
            assert len(indexes) == len(previous_indexes) + 15
            assert all(index in indexes for index in previous_indexes)


def financial_functions(database: TestPostgres) -> list[asyncpg.Record]:
    return query(
        database,
        "SELECT proname, pg_get_functiondef(p.oid), proacl FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname='public' AND starts_with(proname,'financial_') "
        "ORDER BY proname",
    )


def assert_transition_migration(
    database: TestPostgres,
    invalid: Callable[[AsyncConnection], Awaitable[object]],
    repair: Callable[[AsyncConnection], Awaitable[object]],
    *,
    constraint: str,
) -> None:
    before = snapshot(database)
    with pytest.raises(DBAPIError) as failure:
        command(database, invalid, runtime=True)
    error = failure.value.orig
    assert error is not None and getattr(error, "sqlstate", None) == "23514"
    assert getattr(error.__cause__, "constraint_name", None) == constraint
    assert snapshot(database) == before

    assert database.alembic("downgrade", "0015").returncode == 0
    previous_functions = financial_functions(database)
    command(database, invalid, runtime=True)
    invalid_history = snapshot(database)
    assert invalid_history != before

    sql = database.alembic("upgrade", "0015:0016", "--sql")
    assert sql.returncode == 0, sql.stderr
    result = database.psql(
        "\\set VERBOSITY verbose\nSET ROLE financeiq_migrator;\n" + sql.stdout,
        check=False,
    )
    assert result.returncode != 0 and "23514" in result.stderr
    assert constraint in result.stderr
    result = database.alembic("upgrade", "head")
    assert result.returncode != 0
    assert database.alembic("current").stdout.strip() == "0015"
    assert financial_functions(database) == previous_functions
    assert snapshot(database) == invalid_history

    command(database, repair, runtime=True)
    repaired_history = snapshot(database)
    for direction, target in (
        ("upgrade", "head"),
        ("downgrade", "0015"),
        ("upgrade", "head"),
    ):
        result = database.alembic(direction, target)
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == repaired_history
        if target == "0015":
            assert financial_functions(database) == previous_functions


async def prepare_invalid_transition(
    connection: AsyncConnection, constraint: str
) -> Callable[[AsyncConnection], Awaitable[UUID]]:
    if constraint == "transactions_link_refund_linked":
        value = await book(connection, ("30.00",))
        (fact,) = value.facts
        await classify(connection, value, fact)
        await classify(
            connection,
            value,
            fact,
            kind="confirm_unlinked_refund",
            changes={"kind": "refund", "category_origin": "manual"},
            consents=["unlinked_refund", "unverified_limit"],
        )

        async def change_refund(connection: AsyncConnection) -> UUID:
            return await classify(
                connection,
                value,
                fact,
                kind="link_refund",
                changes={
                    "kind": "income",
                    "category_origin": "none",
                    "refund_action_id": None,
                },
            )

        return change_refund

    value = await book(connection)
    (fact,) = value.facts
    if constraint == "transfer_links_replace_pair":
        credits = await book(connection, ("100.00",), owner=value.owner)
        (incoming,) = credits.facts
        old_link = await transfer(connection, value, fact, incoming)

        async def split_transfer(connection: AsyncConnection) -> UUID:
            links = [(uuid4(), fact, None), (uuid4(), None, incoming)]
            action_id, _ = await action(
                connection,
                value.owner,
                "replace_transfer",
                parameters={
                    "ended_transfer_link_id": str(old_link),
                    "transfer_links": [
                        {
                            "id": str(link_id),
                            "outgoing_transaction_id": str(debit) if debit else None,
                            "incoming_transaction_id": str(credit) if credit else None,
                        }
                        for link_id, debit, credit in links
                    ],
                },
                result={"transaction_ids": [str(fact), str(incoming)]},
                consents=["own_accounts"],
            )
            await connection.execute(
                text(
                    "UPDATE transfer_links SET ended_by_action_id=:action WHERE id=:id"
                ),
                {"action": action_id, "id": old_link},
            )
            for link_id, debit, credit in links:
                await connection.execute(
                    text(
                        "INSERT INTO transfer_links(id,user_id,outgoing_transaction_id,"
                        "incoming_transaction_id,confirmation_action_id) "
                        "VALUES (:id,:owner,:debit,:credit,:action)"
                    ),
                    {
                        "id": link_id,
                        "owner": value.owner,
                        "debit": debit,
                        "credit": credit,
                        "action": action_id,
                    },
                )
            for side in (fact, incoming):
                before = await transaction_snapshot(connection, side)
                await connection.execute(
                    text("UPDATE transactions SET last_action_id=:action WHERE id=:id"),
                    {"action": action_id, "id": side},
                )
                await item(connection, value.owner, action_id, side, before)
            return action_id

        return split_transfer

    category, rule = uuid4(), uuid4()
    await connection.execute(
        text(
            "INSERT INTO categories(id,user_id,name,name_key,kind) "
            "VALUES (:id,:owner,'Synthetic','synthetic','expense')"
        ),
        {"id": category, "owner": value.owner},
    )
    if constraint == "transactions_set_kind_clear_category":
        await classify(
            connection,
            value,
            fact,
            kind="set_category",
            changes={"category_id": category, "category_origin": "manual"},
        )
        changes: dict[str, object] = {
            "kind": "unclassified",
            "category_id": None,
            "category_origin": "none",
        }
    else:
        await classify(connection, value, fact)
        await connection.execute(
            text(
                "INSERT INTO categorization_rules(id,user_id,category_id,pattern,priority) "
                "VALUES (:id,:owner,:category,'x',10)"
            ),
            {"id": rule, "owner": value.owner, "category": category},
        )
        changes = {
            "kind": "expense",
            "category_id": category,
            "category_origin": "rule",
            "categorization_rule_id": rule,
        }

    async def change_kind(connection: AsyncConnection) -> UUID:
        before = await transaction_snapshot(connection, fact)
        return await classify(
            connection,
            value,
            fact,
            changes=changes,
            parameters={
                "transaction_id": str(fact),
                "kind": changes["kind"],
                "expected_revision": before["revision"],
                "clear_category": False,
            },
        )

    return change_kind


@pytest.mark.parametrize(
    "constraint",
    [
        "transactions_link_refund_linked",
        "transfer_links_replace_pair",
        "transactions_set_kind_clear_category",
        "transactions_set_kind_preserve_category",
    ],
)
def test_new_transition_guards_keep_preexisting_history(
    constraint_database: TestPostgres, constraint: str
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0016").returncode == 0
    previous_functions = financial_functions(database)

    async def prepare(
        connection: AsyncConnection,
    ) -> Callable[[AsyncConnection], Awaitable[UUID]]:
        return await prepare_invalid_transition(connection, constraint)

    legacy = command(database, prepare, runtime=True)
    new = command(database, prepare, runtime=True)
    previous_history = snapshot(database)
    legacy_id = command(database, legacy, runtime=True)
    invalid_history = snapshot(database)
    assert invalid_history != previous_history

    result = database.alembic("upgrade", "0017")
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == invalid_history

    async def check_immediately(connection: AsyncConnection) -> UUID:
        await connection.execute(
            text("SET CONSTRAINTS public.financial_action_transition IMMEDIATE")
        )
        return await new(connection)

    for operation in (new, check_immediately):
        with pytest.raises(DBAPIError) as failure:
            command(database, operation, runtime=True)
        error = failure.value.orig
        assert error is not None and getattr(error, "sqlstate", None) == "23514"
        assert getattr(error.__cause__, "constraint_name", None) == constraint
        assert snapshot(database) == invalid_history

    diagnostics = query(
        database,
        "SELECT a.id, v.violation FROM public.financial_actions a "
        "CROSS JOIN LATERAL public.financial_transition_violations(a.user_id,a.id) v",
    )
    assert [tuple(row) for row in diagnostics] == [(legacy_id, constraint)]

    assert database.alembic("downgrade", "0016").returncode == 0
    assert financial_functions(database) == previous_functions
    assert snapshot(database) == invalid_history

    offline_upgrade = database.alembic("upgrade", "0016:0017", "--sql")
    assert offline_upgrade.returncode == 0, offline_upgrade.stderr
    database.psql("SET ROLE financeiq_migrator;\n" + offline_upgrade.stdout)
    assert snapshot(database) == invalid_history


async def prepare_category_removal(
    connection: AsyncConnection, kind: str
) -> Callable[[AsyncConnection, bool | str | None], Awaitable[UUID]]:
    debit = await book(connection)
    credit = await book(connection, ("100.00",), owner=debit.owner)
    (outgoing,) = debit.facts
    (incoming,) = credit.facts
    old_link = (
        await transfer(connection, debit, outgoing)
        if kind == "replace_transfer"
        else None
    )
    category = uuid4()
    await connection.execute(
        text(
            "INSERT INTO categories(id,user_id,name,name_key,kind) "
            "VALUES (:id,:owner,:name,:name,'income')"
        ),
        {"id": category, "owner": credit.owner, "name": str(category)},
    )
    await classify(
        connection,
        credit,
        incoming,
        kind="set_category",
        changes={"category_id": category, "category_origin": "manual"},
    )

    async def remove(connection: AsyncConnection, consent: bool | str | None) -> UUID:
        if kind == "link_refund":
            return await classify(
                connection,
                credit,
                incoming,
                kind=kind,
                changes={
                    "kind": "refund",
                    "refund_of_transaction_id": outgoing,
                    "category_id": None,
                    "category_origin": "none",
                },
                consents=["clear_category"] if consent is True else [],
            )
        link = uuid4()
        request = {} if consent is None else {"clear_categories": consent}
        consents = ["own_accounts"]
        if kind == "replace_transfer" and consent is True:
            consents.append("clear_categories")
        action_id, _ = await action(
            connection,
            credit.owner,
            kind,
            parameters={
                "request": request,
                "transfer_links": [
                    {
                        "id": str(link),
                        "outgoing_transaction_id": str(outgoing),
                        "incoming_transaction_id": str(incoming),
                    }
                ],
            },
            result={"transaction_ids": [str(outgoing), str(incoming)]},
            consents=consents,
        )
        if old_link is not None:
            await connection.execute(
                text(
                    "UPDATE transfer_links SET ended_by_action_id=:action WHERE id=:old"
                ),
                {"action": action_id, "old": old_link},
            )
        await write_transfer_link(
            connection, credit, action_id, link, outgoing, incoming
        )
        return action_id

    return remove


@pytest.mark.parametrize(
    ("kind", "constraint"),
    [
        ("confirm_transfer", "transactions_transfer_clear_categories"),
        ("replace_transfer", "transactions_transfer_clear_categories"),
        ("link_refund", "transactions_link_refund_clear_category"),
    ],
)
def test_category_removal_requires_recorded_consent(
    constraint_database: TestPostgres, kind: str, constraint: str
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0017").returncode == 0

    async def prepare(
        connection: AsyncConnection,
    ) -> Callable[[AsyncConnection, bool | str | None], Awaitable[UUID]]:
        return await prepare_category_removal(connection, kind)

    legacy = command(database, prepare, runtime=True)
    new = command(database, prepare, runtime=True)

    async def unconfirmed(connection: AsyncConnection) -> UUID:
        return await legacy(connection, None)

    legacy_id = command(database, unconfirmed, runtime=True)
    history = snapshot(database)
    result = database.alembic("upgrade", "0018")
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == history

    async def no_consent(connection: AsyncConnection) -> UUID:
        return await new(connection, None)

    assert_runtime_transition_rejected(database, no_consent, constraint)

    if kind == "confirm_transfer":

        async def false_consent(connection: AsyncConnection) -> UUID:
            return await new(connection, False)

        async def text_consent(connection: AsyncConnection) -> UUID:
            return await new(connection, "true")

        for operation in (false_consent, text_consent):
            assert_runtime_transition_rejected(database, operation, constraint)

    diagnostics = query(
        database,
        "SELECT a.id, v.violation FROM public.financial_actions a "
        "CROSS JOIN LATERAL public.financial_transition_violations(a.user_id,a.id) v",
    )
    assert [tuple(row) for row in diagnostics] == [(legacy_id, constraint)]

    async def confirmed(connection: AsyncConnection) -> UUID:
        return await new(connection, True)

    command(database, confirmed, runtime=True)


def assert_runtime_transition_rejected(
    database: TestPostgres,
    operation: Callable[[AsyncConnection], Awaitable[UUID]],
    constraint: str,
) -> None:
    before = snapshot(database)

    async def check_immediately(connection: AsyncConnection) -> UUID:
        result = await operation(connection)
        await connection.execute(
            text("SET CONSTRAINTS public.financial_action_transition IMMEDIATE")
        )
        return result

    for attempt in (operation, check_immediately):
        with pytest.raises(DBAPIError) as failure:
            command(database, attempt, runtime=True)
        error = failure.value.orig
        assert error is not None and getattr(error, "sqlstate", None) == "23514"
        assert getattr(error.__cause__, "constraint_name", None) == constraint
        assert snapshot(database) == before


def test_set_kind_plan_rejects_stale_revision(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0019").returncode == 0
    previous_functions = financial_functions(database)

    async def prepare(connection: AsyncConnection) -> tuple[Book, Book]:
        legacy = await book(connection)
        current = await book(connection)
        for value in (legacy, current):
            await classify(connection, value, value.facts[0])
        return legacy, current

    legacy, current = command(database, prepare, runtime=True)

    async def change(connection: AsyncConnection, value: Book, revision: int) -> UUID:
        fact = value.facts[0]
        return await classify(
            connection,
            value,
            fact,
            changes={"kind": "expense"},
            parameters={
                "transaction_id": str(fact),
                "kind": "expense",
                "expected_revision": revision,
                "clear_category": False,
            },
        )

    async def stale_legacy(connection: AsyncConnection) -> UUID:
        return await change(connection, legacy, 1)

    legacy_id = command(database, stale_legacy, runtime=True)
    history = snapshot(database)
    result = database.alembic("upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == history

    async def stale_current(connection: AsyncConnection) -> UUID:
        return await change(connection, current, 1)

    constraint = "transactions_set_kind_plan"
    assert_runtime_transition_rejected(database, stale_current, constraint)
    assert [
        tuple(row)
        for row in query(
            database,
            "SELECT a.id, v.violation FROM public.financial_actions a "
            "CROSS JOIN LATERAL public.financial_transition_violations(a.user_id,a.id) v "
            f"WHERE a.id='{legacy_id}'",
        )
    ] == [(legacy_id, constraint)]

    async def current_revision(connection: AsyncConnection) -> UUID:
        return await change(connection, current, 2)

    current_id = command(database, current_revision, runtime=True)

    async def conflicts(connection: AsyncConnection) -> tuple[bool, bool, bool]:
        result = await connection.execute(
            text(
                "SELECT public.has_transaction_action_conflict(:owner,:legacy),"
                "public.has_transaction_action_conflict(:other,:legacy),"
                "public.has_transaction_action_conflict(:other,:current)"
            ),
            {
                "owner": legacy.owner,
                "legacy": legacy_id,
                "other": current.owner,
                "current": current_id,
            },
        )
        saved, foreign, valid = result.one()
        return bool(saved), bool(foreign), bool(valid)

    assert command(database, conflicts, runtime=True) == (True, False, False)
    history = snapshot(database)
    assert database.alembic("downgrade", "0019").returncode == 0
    assert financial_functions(database) == previous_functions
    offline_upgrade = database.alembic("upgrade", "0019:head", "--sql")
    assert offline_upgrade.returncode == 0, offline_upgrade.stderr
    database.psql("SET ROLE financeiq_migrator;\n" + offline_upgrade.stdout)
    assert snapshot(database) == history


async def category_for(connection: AsyncConnection, owner: UUID) -> UUID:
    category = uuid4()
    await connection.execute(
        text(
            "INSERT INTO categories(id,user_id,name,name_key,kind) VALUES (:id,:owner,:name,:name,'expense')"
        ),
        {"id": category, "owner": owner, "name": str(category)},
    )
    return category


async def write_plan_item(
    connection: AsyncConnection, value: Book, identity: UUID, fact: UUID, kind: str
) -> None:
    before = await transaction_snapshot(connection, fact)
    await connection.execute(
        text("UPDATE transactions SET kind=:kind,last_action_id=:action WHERE id=:id"),
        {"kind": kind, "action": identity, "id": fact},
    )
    await item(connection, value.owner, identity, fact, before)


async def inconsistent_transaction_plan(connection: AsyncConnection, case: str) -> UUID:
    if case == "set_category_stale":
        value = await book(connection)
        fact = value.facts[0]
        await classify(
            connection,
            value,
            fact,
            kind="set_category",
            changes={"category_origin": "manual"},
        )
        category = await category_for(connection, value.owner)
        return await classify(
            connection,
            value,
            fact,
            kind="set_category",
            changes={"category_id": category, "category_origin": "manual"},
            parameters={
                "transaction_id": str(fact),
                "category_id": str(category),
                "expected_revision": 1,
            },
        )

    if case.startswith("set_kind_"):
        value = await book(connection, ("100.00", "50.00"))
        target, other = value.facts
        if case in ("set_kind_other_type", "set_kind_wrong_type"):
            actual = other if case == "set_kind_other_type" else target
            await classify(connection, value, actual)
            return await classify(
                connection,
                value,
                actual,
                changes={"kind": "income"},
                parameters={
                    "transaction_id": str(target),
                    "kind": "unclassified",
                    "expected_revision": 2,
                },
            )
        identity, _ = await action(
            connection,
            value.owner,
            "set_kind",
            parameters={
                "transaction_id": str(target),
                "kind": "unclassified",
                "expected_revision": 1,
            },
            result={"transaction_ids": [str(target), str(other)]},
        )
        for fact in value.facts:
            await write_plan_item(connection, value, identity, fact, "unclassified")
        return identity

    if case.startswith("confirm_transfer_"):
        value = await book(connection, ("-100.00", "-50.00"))
        target, other = value.facts
        incoming = None
        counterpart = None
        if case == "confirm_transfer_stale":
            await classify(connection, value, target)
        if case == "confirm_transfer_stale_counterpart":
            credit = await book(connection, ("100.00",), owner=value.owner)
            incoming = credit.facts[0]
            await classify(connection, credit, incoming)
            counterpart = {"transaction_id": str(incoming), "expected_revision": 1}
        if case.startswith("confirm_transfer_extra"):
            await transfer(connection, value, other)
        link, actual = (
            uuid4(),
            other if case == "confirm_transfer_wrong_side" else target,
        )
        sides = [str(actual)]
        if incoming is not None:
            sides.append(str(incoming))
        if case.startswith("confirm_transfer_extra"):
            sides.append(str(other))
        identity, _ = await action(
            connection,
            value.owner,
            "confirm_transfer",
            consents=["own_accounts"],
            parameters={
                "request": {
                    "transaction_id": str(target),
                    "expected_revision": 1,
                    "counterpart": counterpart,
                    "clear_categories": False,
                },
                "transfer_links": [
                    {
                        "id": str(link),
                        "outgoing_transaction_id": str(actual),
                        "incoming_transaction_id": str(incoming) if incoming else None,
                    }
                ],
            },
            result={"transaction_ids": sides},
        )
        await write_transfer_link(connection, value, identity, link, actual, incoming)
        if case == "confirm_transfer_extra_after_check":
            await connection.execute(
                text("SET CONSTRAINTS public.financial_action_transition IMMEDIATE")
            )
        if case.startswith("confirm_transfer_extra"):
            await write_plan_item(connection, value, identity, other, "transfer")
        return identity

    if case.startswith(("replace_transfer", "unlink_transfer")):
        value = await book(connection, ("-100.00", "-100.00"))
        credit = await book(connection, ("100.00", "100.00"), owner=value.owner)
        target, actual = value.facts
        wanted_credit, actual_credit = credit.facts
        await transfer(connection, value, target)
        ended = await transfer(connection, value, actual)
        replace = case.startswith("replace_transfer")
        created = uuid4() if replace else None
        parameters = await transfer_change_parameters(
            connection, ended, actual, actual_credit if replace else None, created
        )
        request = parameters["request"]
        assert isinstance(request, dict)
        if case != "replace_transfer_wrong_counterpart":
            request["transaction_id"] = str(target)
        if case in (
            "replace_transfer_wrong_link_and_pair",
            "replace_transfer_wrong_counterpart",
        ):
            request["counterpart_transaction_id"] = str(wanted_credit)
        identity, _ = await action(
            connection,
            value.owner,
            "replace_transfer" if replace else "unlink_transfer",
            parameters=parameters,
            consents=["own_accounts"] if replace else [],
            result={
                "transaction_ids": [str(actual), str(actual_credit)]
                if replace
                else [str(actual)]
            },
        )
        await connection.execute(
            text("UPDATE transfer_links SET ended_by_action_id=:action WHERE id=:id"),
            {"id": ended, "action": identity},
        )
        if created is not None:
            await write_transfer_link(
                connection, value, identity, created, actual, actual_credit
            )
        else:
            await write_plan_item(connection, value, identity, actual, "unclassified")
        return identity

    value = await book(connection, ("-100.00", "30.00", "20.00"))
    original, target, other = value.facts
    category = await category_for(connection, value.owner)
    linked: dict[str, object] = {"kind": "refund", "refund_of_transaction_id": original}
    unlinked: dict[str, object] = {"kind": "refund", "category_origin": "manual"}
    unlink: dict[str, object] = {
        "kind": "unclassified",
        "refund_of_transaction_id": None,
        "refund_action_id": None,
        "category_origin": "none",
    }
    unlinked_consents = ["unlinked_refund", "unverified_limit"]
    if case == "link_refund_category":
        parameters = await refund_parameters(connection, target, "link_refund", linked)
        effects = parameters["effects"]
        assert isinstance(effects, dict)
        effects["after"]["category_id"] = str(category)
        return await classify(
            connection,
            value,
            target,
            kind="link_refund",
            changes=linked,
            parameters=parameters,
        )
    if case == "unlink_refund_wrong_target":
        for fact in (target, other):
            await classify(connection, value, fact, kind="link_refund", changes=linked)
        parameters = await refund_parameters(
            connection, target, "unlink_refund", unlink
        )
        return await classify(
            connection,
            value,
            other,
            kind="unlink_refund",
            changes=unlink,
            parameters=parameters,
        )

    kind = "confirm_unlinked_refund"
    await classify(connection, value, target)
    parameters = await refund_parameters(connection, target, kind, unlinked)
    changes = unlinked | {"category_id": category}
    if case == "confirm_unlinked_refund_wrong_kind":
        await classify(
            connection,
            value,
            target,
            kind=kind,
            changes=unlinked,
            consents=unlinked_consents,
        )
        changes = {
            "kind": "income",
            "category_origin": "none",
            "refund_action_id": None,
        }
    return await classify(
        connection,
        value,
        target,
        kind=kind,
        changes=changes,
        parameters=parameters,
        consents=unlinked_consents,
    )


@pytest.mark.parametrize(
    "case,constraint",
    [
        ("set_category_stale", "transactions_set_category_plan"),
        ("set_kind_extra", "transactions_set_kind_plan"),
        ("set_kind_other_type", "transactions_set_kind_plan"),
        ("set_kind_wrong_type", "transactions_set_kind_plan"),
        ("confirm_transfer_wrong_side", "transfer_links_confirm_plan"),
        ("confirm_transfer_stale", "transfer_links_confirm_plan"),
        ("confirm_transfer_stale_counterpart", "transfer_links_confirm_plan"),
        ("confirm_transfer_extra", "transfer_links_confirm_plan"),
        ("confirm_transfer_extra_after_check", "transfer_links_confirm_plan"),
        ("replace_transfer_wrong_link_and_pair", "transfer_links_replace_plan"),
        ("replace_transfer_wrong_anchor", "transfer_links_replace_plan"),
        ("replace_transfer_wrong_counterpart", "transfer_links_replace_plan"),
        ("unlink_transfer_wrong_target", "transfer_links_unlink_plan"),
        ("link_refund_category", "transactions_link_refund_plan"),
        ("unlink_refund_wrong_target", "transactions_unlink_refund_plan"),
        (
            "confirm_unlinked_refund_category",
            "transactions_confirm_unlinked_refund_plan",
        ),
        (
            "confirm_unlinked_refund_wrong_kind",
            "transactions_confirm_unlinked_refund_plan",
        ),
    ],
)
def test_accepted_transaction_plan_at_commit_and_immediate(
    constraint_database: TestPostgres, case: str, constraint: str
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0019").returncode == 0

    async def write(connection: AsyncConnection) -> UUID:
        return await inconsistent_transaction_plan(connection, case)

    legacy_id = command(database, write, runtime=True)
    history = snapshot(database)
    result = database.alembic("upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == history
    assert [
        row[0]
        for row in query(
            database,
            "SELECT v.violation FROM public.financial_actions a "
            "CROSS JOIN LATERAL public.financial_transition_violations(a.user_id,a.id) v "
            f"WHERE a.id='{legacy_id}'",
        )
    ] == [constraint]
    assert_runtime_transition_rejected(database, write, constraint)


@pytest.mark.parametrize("write_second", [True, False])
def test_confirm_transfer_accepts_only_one_link(
    constraint_database: TestPostgres, write_second: bool
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0017").returncode == 0
    previous_functions = financial_functions(database)

    async def prepare(connection: AsyncConnection) -> tuple[Book, Book]:
        return await book(connection, ("-100.00", "-50.00")), await book(
            connection, ("-100.00", "-50.00")
        )

    legacy, new = command(database, prepare, runtime=True)

    async def legacy_confirmation(connection: AsyncConnection) -> UUID:
        return await confirm_transfers_in_one_action(
            connection, legacy, write_second=write_second
        )

    legacy_id = command(database, legacy_confirmation, runtime=True)
    history = snapshot(database)
    result = database.alembic("upgrade", "0018")
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == history

    async def invalid_confirmation(connection: AsyncConnection) -> UUID:
        return await confirm_transfers_in_one_action(
            connection, new, write_second=write_second
        )

    constraint = "transfer_links_confirm_single"
    assert_runtime_transition_rejected(database, invalid_confirmation, constraint)
    diagnostics = query(
        database,
        "SELECT a.id, v.violation FROM public.financial_actions a "
        "CROSS JOIN LATERAL public.financial_transition_violations(a.user_id,a.id) v",
    )
    assert [tuple(row) for row in diagnostics] == [(legacy_id, constraint)]
    assert database.alembic("downgrade", "0017").returncode == 0
    assert financial_functions(database) == previous_functions
    assert snapshot(database) == history

    offline_upgrade = database.alembic("upgrade", "0017:0018", "--sql")
    assert offline_upgrade.returncode == 0, offline_upgrade.stderr
    database.psql("SET ROLE financeiq_migrator;\n" + offline_upgrade.stdout)
    assert snapshot(database) == history


async def prepare_category_selection(
    connection: AsyncConnection, case: str
) -> Callable[[AsyncConnection, bool], Awaitable[UUID]]:
    value = await book(connection, ("-100.00", "-50.00"))
    fact, other_fact = value.facts
    selected, other_category = uuid4(), uuid4()
    for category in (selected, other_category):
        await connection.execute(
            text(
                "INSERT INTO categories(id,user_id,name,name_key,kind) "
                "VALUES (:id,:owner,:name,:name,'expense')"
            ),
            {"id": category, "owner": value.owner, "name": str(category)},
        )
    if case in ("keep_category", "unexpected_removal"):
        await classify(
            connection,
            value,
            fact,
            kind="set_category",
            changes={"category_id": other_category, "category_origin": "manual"},
        )

    async def write(connection: AsyncConnection, matches: bool) -> UUID:
        planned_category = (
            None if case in ("keep_category", "missing_category") else selected
        )
        actual = planned_category
        if not matches:
            if case in ("wrong_category", "keep_category"):
                actual = other_category if case == "wrong_category" else selected
            elif case == "unexpected_removal":
                actual = None
        before = await transaction_snapshot(connection, fact)
        parameters: dict[str, object] = {
            "transaction_id": str(
                other_fact if not matches and case == "target" else fact
            ),
            "expected_revision": before["revision"],
        }
        if matches or case != "missing_category":
            parameters["category_id"] = (
                str(planned_category) if planned_category else None
            )
        return await classify(
            connection,
            value,
            fact,
            kind="set_category",
            changes={"category_id": actual, "category_origin": "manual"},
            parameters=parameters,
        )

    return write


async def prepare_refund_selection(
    connection: AsyncConnection, case: str
) -> Callable[[AsyncConnection, bool], Awaitable[UUID]]:
    value = await book(connection, ("-100.00", "-100.00", "-100.00", "30.00"))
    previous, selected, other_original, fact = value.facts
    if case == "replacement":
        await classify(
            connection,
            value,
            fact,
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": previous},
        )

    async def write(connection: AsyncConnection, matches: bool) -> UUID:
        actual = selected if matches or case == "effects" else other_original
        preview = other_original if not matches and case == "effects" else selected
        return await classify(
            connection,
            value,
            fact,
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": actual},
            parameters={
                "request": {
                    "transaction_id": str(fact),
                    "choice": {
                        "operation": "link",
                        "original_transaction_id": str(selected),
                    },
                },
                "effects": {
                    "id": str(fact),
                    "after": {"refund_of_transaction_id": str(preview)},
                },
            },
        )

    return write


async def prepare_transfer_selection(
    connection: AsyncConnection, case: str
) -> Callable[[AsyncConnection, bool], Awaitable[UUID]]:
    value = await book(connection, ("-100.00", "-50.00"))
    first, second = value.facts
    first_link = await transfer(connection, value, first)
    second_link = await transfer(connection, value, second)

    async def write(connection: AsyncConnection, matches: bool) -> UUID:
        completed = [(first_link, first)]
        if not matches and case in ("multiple", "after_constraint_check"):
            completed.append((second_link, second))
        elif not matches and case == "wrong_link":
            completed = [(second_link, second)]
        identity, _ = await action(
            connection,
            value.owner,
            "unlink_transfer",
            parameters={
                "ended_transfer_link_id": str(first_link),
                "transfer_links": [str(uuid4())]
                if not matches and case == "planned_new_link"
                else [],
            },
            result={"transaction_ids": [str(side) for _, side in completed]},
        )
        for link, side in completed:
            before = await transaction_snapshot(connection, side)
            await connection.execute(
                text(
                    "UPDATE transfer_links SET ended_by_action_id=:action WHERE id=:id"
                ),
                {"id": link, "action": identity},
            )
            await connection.execute(
                text(
                    "UPDATE transactions SET kind='unclassified',last_action_id=:action WHERE id=:id"
                ),
                {"id": side, "action": identity},
            )
            await item(connection, value.owner, identity, side, before)
            if case == "after_constraint_check" and link == first_link:
                await connection.execute(
                    text("SET CONSTRAINTS public.financial_action_transition IMMEDIATE")
                )
        return identity

    return write


@pytest.mark.parametrize(
    ("prepare", "case", "constraint"),
    [
        *(
            (prepare_category_selection, case, "transactions_set_category_plan")
            for case in (
                "wrong_category",
                "keep_category",
                "unexpected_removal",
                "missing_category",
                "target",
            )
        ),
        *(
            (prepare_refund_selection, case, "transactions_link_refund_plan")
            for case in ("initial_link", "replacement", "effects")
        ),
        *(
            (prepare_transfer_selection, case, "transfer_links_unlink_plan")
            for case in (
                "wrong_link",
                "multiple",
                "after_constraint_check",
                "planned_new_link",
            )
        ),
    ],
)
def test_financial_actions_match_their_accepted_plan(
    constraint_database: TestPostgres,
    prepare: Callable[
        [AsyncConnection, str],
        Awaitable[Callable[[AsyncConnection, bool], Awaitable[UUID]]],
    ],
    case: str,
    constraint: str,
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0018").returncode == 0
    previous_functions = financial_functions(database)

    async def seed(
        connection: AsyncConnection,
    ) -> Callable[[AsyncConnection, bool], Awaitable[UUID]]:
        return await prepare(connection, case)

    legacy = command(database, seed, runtime=True)
    current = command(database, seed, runtime=True)

    async def legacy_mismatch(connection: AsyncConnection) -> UUID:
        return await legacy(connection, False)

    legacy_id = command(database, legacy_mismatch, runtime=True)
    history = snapshot(database)
    result = database.alembic("upgrade", "0019")
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == history

    async def new_mismatch(connection: AsyncConnection) -> UUID:
        return await current(connection, False)

    assert_runtime_transition_rejected(database, new_mismatch, constraint)

    async def matching_plan(connection: AsyncConnection) -> UUID:
        return await current(connection, True)

    command(database, matching_plan, runtime=True)
    diagnostics = query(
        database,
        "SELECT a.id, v.violation FROM public.financial_actions a "
        "CROSS JOIN LATERAL public.financial_transition_violations(a.user_id,a.id) v",
    )
    assert [tuple(row) for row in diagnostics] == [(legacy_id, constraint)]

    history = snapshot(database)
    assert database.alembic("downgrade", "0018").returncode == 0
    assert financial_functions(database) == previous_functions
    offline_upgrade = database.alembic("upgrade", "0018:0019", "--sql")
    assert offline_upgrade.returncode == 0, offline_upgrade.stderr
    database.psql("SET ROLE financeiq_migrator;\n" + offline_upgrade.stdout)
    assert snapshot(database) == history


@pytest.mark.parametrize("cancelled", [False, True])
def test_set_category_cannot_overwrite_manual_removal_with_a_rule(
    constraint_database: TestPostgres, cancelled: bool
) -> None:
    category, rule = uuid4(), uuid4()
    manual_removal: dict[str, object] = {
        "category_id": None,
        "category_origin": "manual",
        "categorization_rule_id": None,
    }

    async def seed(connection: AsyncConnection) -> Book:
        value = await book(connection)
        parameters = {"owner": value.owner, "category": category, "rule": rule}
        await connection.execute(
            text(
                "INSERT INTO categories(id,user_id,name,name_key,kind) "
                "VALUES (:category,:owner,'Synthetic','synthetic','expense')"
            ),
            parameters,
        )
        await connection.execute(
            text(
                "INSERT INTO categorization_rules(id,user_id,category_id,pattern,priority) "
                "VALUES (:rule,:owner,:category,'x',10)"
            ),
            parameters,
        )
        await classify(
            connection,
            value,
            value.facts[0],
            kind="set_category",
            changes=manual_removal,
        )
        return value

    value = command(constraint_database, seed, runtime=True)

    async def assign_rule(connection: AsyncConnection) -> UUID:
        return await classify(
            connection,
            value,
            value.facts[0],
            kind="set_category",
            changes={
                "category_id": category,
                "category_origin": "rule",
                "categorization_rule_id": rule,
            },
        )

    async def repair(connection: AsyncConnection) -> None:
        if cancelled:
            await cancel(connection, value)
        else:
            await classify(
                connection,
                value,
                value.facts[0],
                kind="set_category",
                changes=manual_removal,
            )

    assert_transition_migration(
        constraint_database,
        assign_rule,
        repair,
        constraint="transactions_set_category_manual_origin",
    )


def test_replacing_transfer_cannot_classify_excluded_credit_as_income(
    constraint_database: TestPostgres,
) -> None:
    async def seed(connection: AsyncConnection) -> tuple[Book, Book, UUID]:
        debit = await book(connection)
        credits = await book(connection, ("100.00", "100.00"), owner=debit.owner)
        old_link = await transfer(connection, debit, debit.facts[0], credits.facts[0])
        return debit, credits, old_link

    debit, credits, old_link = command(constraint_database, seed, runtime=True)
    (outgoing,) = debit.facts
    excluded, replacement = credits.facts

    async def replace(connection: AsyncConnection) -> None:
        new_link = uuid4()
        action_id, _ = await action(
            connection,
            debit.owner,
            "replace_transfer",
            parameters={
                "transfer_links": [
                    {
                        "id": str(new_link),
                        "outgoing_transaction_id": str(outgoing),
                        "incoming_transaction_id": str(replacement),
                    }
                ]
            },
            result={
                "transaction_ids": [
                    str(side) for side in (outgoing, replacement, excluded)
                ]
            },
            consents=["own_accounts"],
        )
        await connection.execute(
            text("UPDATE transfer_links SET ended_by_action_id=:action WHERE id=:old"),
            {"action": action_id, "old": old_link},
        )
        await connection.execute(
            text(
                "INSERT INTO transfer_links(id,user_id,outgoing_transaction_id,incoming_transaction_id,confirmation_action_id) "
                "VALUES (:id,:owner,:outgoing,:incoming,:action)"
            ),
            {
                "id": new_link,
                "owner": debit.owner,
                "outgoing": outgoing,
                "incoming": replacement,
                "action": action_id,
            },
        )
        for side, kind in (
            (outgoing, "transfer"),
            (replacement, "transfer"),
            (excluded, "income"),
        ):
            before = await transaction_snapshot(connection, side)
            await connection.execute(
                text(
                    "UPDATE transactions SET kind=:kind,last_action_id=:action WHERE id=:id"
                ),
                {"id": side, "action": action_id, "kind": kind},
            )
            await item(connection, debit.owner, action_id, side, before)
        await classify(
            connection,
            credits,
            excluded,
            kind="set_category",
            changes={"category_origin": "manual"},
        )

    async def repair(connection: AsyncConnection) -> UUID:
        return await classify(
            connection,
            credits,
            excluded,
            changes={"kind": "unclassified", "category_origin": "none"},
        )

    assert_transition_migration(
        constraint_database,
        replace,
        repair,
        constraint="transactions_replace_transfer_unclassified",
    )


def test_unlinked_refund_cannot_be_confirmed_directly_from_income(
    constraint_database: TestPostgres,
) -> None:
    category = uuid4()

    async def seed(connection: AsyncConnection) -> Book:
        value = await book(connection, ("30.00",))
        await connection.execute(
            text(
                "INSERT INTO categories(id,user_id,name,name_key,kind) "
                "VALUES (:id,:owner,'Synthetic','synthetic','expense')"
            ),
            {"id": category, "owner": value.owner},
        )
        return value

    value = command(constraint_database, seed, runtime=True)
    (refund,) = value.facts

    async def confirm(connection: AsyncConnection) -> None:
        await classify(
            connection,
            value,
            refund,
            kind="confirm_unlinked_refund",
            changes={"kind": "refund", "category_origin": "manual"},
            consents=["unlinked_refund", "unverified_limit"],
        )
        await classify(
            connection,
            value,
            refund,
            kind="set_category",
            changes={"category_id": category},
        )

    async def repair(connection: AsyncConnection) -> UUID:
        return await classify(
            connection,
            value,
            refund,
            kind="unlink_refund",
            changes={
                "kind": "unclassified",
                "category_id": None,
                "category_origin": "none",
                "refund_action_id": None,
            },
        )

    assert_transition_migration(
        constraint_database,
        confirm,
        repair,
        constraint="transactions_confirm_unlinked_refund_from_unclassified",
    )


def test_unlinked_refund_limit_upgrade_preserves_history_and_rejects_new_confirmation(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    result = database.alembic("downgrade", "0013")
    assert result.returncode == 0, result.stderr

    async def seed(connection: AsyncConnection) -> Book:
        value = await book(connection, ("-100.00", "60.00", "60.00"))
        original, candidate, competing = value.facts
        linked = {"kind": "refund", "refund_of_transaction_id": original}
        await classify(connection, value, candidate, kind="link_refund", changes=linked)
        await classify(
            connection,
            value,
            candidate,
            kind="unlink_refund",
            changes={
                "kind": "unclassified",
                "refund_of_transaction_id": None,
                "refund_action_id": None,
            },
        )
        await classify(connection, value, competing, kind="link_refund", changes=linked)
        return value

    value = command(database, seed, runtime=True)
    _, candidate, _ = value.facts

    async def confirm(connection: AsyncConnection) -> None:
        await classify(
            connection,
            value,
            candidate,
            kind="confirm_unlinked_refund",
            changes={"kind": "refund", "category_origin": "manual"},
            consents=["unlinked_refund", "unverified_limit"],
        )

    command(database, confirm, runtime=True)
    legacy_data = snapshot(database)
    legacy_functions = financial_functions(database)
    for direction, target in (
        ("upgrade", "head"),
        ("downgrade", "0013"),
        ("upgrade", "head"),
    ):
        result = database.alembic(direction, target)
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == legacy_data
        if target == "0013":
            assert financial_functions(database) == legacy_functions

    async def unlink(connection: AsyncConnection) -> None:
        await classify(
            connection,
            value,
            candidate,
            kind="unlink_refund",
            changes={
                "kind": "unclassified",
                "refund_action_id": None,
                "category_origin": "none",
            },
        )

    command(database, unlink, runtime=True)
    before = snapshot(database)
    with pytest.raises(DBAPIError) as failure:
        command(database, confirm, runtime=True)
    error = failure.value.orig
    assert error is not None
    assert getattr(error, "sqlstate", None) == "23514"
    assert getattr(error.__cause__, "constraint_name", None) == (
        "transactions_unlinked_refund_historical_limit"
    )
    assert snapshot(database) == before


@pytest.mark.parametrize(
    ("amount", "ordinary_kind"), [("60.00", "income"), ("-60.00", "expense")]
)
def test_refund_unlink_upgrade_rejects_invalid_writes_and_live_history(
    constraint_database: TestPostgres, amount: str, ordinary_kind: str
) -> None:
    database = constraint_database
    result = database.alembic("downgrade", "0014")
    assert result.returncode == 0, result.stderr
    previous_functions = financial_functions(database)

    async def confirm(connection: AsyncConnection, value: Book) -> None:
        await classify(
            connection,
            value,
            value.facts[0],
            changes={"kind": "unclassified", "category_origin": "none"},
        )
        await classify(
            connection,
            value,
            value.facts[0],
            kind="confirm_unlinked_refund",
            changes={"kind": "refund", "category_origin": "manual"},
            consents=["unlinked_refund", "unverified_limit"],
        )

    async def seed(connection: AsyncConnection) -> Book:
        value = await book(connection, (amount,))
        await confirm(connection, value)
        return value

    value = command(database, seed, runtime=True)
    fact = value.facts[0]

    async def invalid_unlink(connection: AsyncConnection) -> None:
        await classify(
            connection,
            value,
            fact,
            kind="unlink_refund",
            changes={
                "kind": ordinary_kind,
                "refund_action_id": None,
                "category_origin": "none",
            },
        )

    async def change_category(connection: AsyncConnection) -> None:
        await classify(
            connection,
            value,
            fact,
            kind="set_category",
            changes={"category_origin": "manual"},
        )

    command(database, invalid_unlink, runtime=True)
    command(database, change_category, runtime=True)
    invalid_history = snapshot(database)
    result = database.alembic("upgrade", "head")
    assert result.returncode != 0
    assert database.alembic("current").stdout.strip() == "0014"
    assert financial_functions(database) == previous_functions
    assert snapshot(database) == invalid_history

    async def reclassify(connection: AsyncConnection) -> None:
        await classify(
            connection,
            value,
            fact,
            changes={"kind": "unclassified", "category_origin": "none"},
        )
        await classify(connection, value, fact, changes={"kind": ordinary_kind})

    command(database, reclassify, runtime=True)
    corrected_history = snapshot(database)
    for direction, target in (
        ("upgrade", "head"),
        ("downgrade", "0014"),
        ("upgrade", "head"),
    ):
        result = database.alembic(direction, target)
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == corrected_history
        if target == "0014":
            assert financial_functions(database) == previous_functions

    async def confirm_again(connection: AsyncConnection) -> None:
        await confirm(connection, value)

    command(database, confirm_again, runtime=True)
    before = snapshot(database)
    with pytest.raises(DBAPIError) as failure:
        command(database, invalid_unlink, runtime=True)
    error = failure.value.orig
    assert error is not None
    assert getattr(error, "sqlstate", None) == "23514"
    assert getattr(error.__cause__, "constraint_name", None) == (
        "transactions_unlink_refund_unclassified"
    )
    assert snapshot(database) == before

    async def valid_unlink(connection: AsyncConnection) -> dict[str, object]:
        await classify(
            connection,
            value,
            fact,
            kind="unlink_refund",
            changes={
                "kind": "unclassified",
                "refund_action_id": None,
                "category_origin": "none",
            },
        )
        return await transaction_snapshot(connection, fact)

    after = command(database, valid_unlink, runtime=True)
    assert after["kind"] == "unclassified"
    assert after["refund_action_id"] is None


def test_archived_category_upgrade_rejects_new_origin_for_same_category(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    result = database.alembic("downgrade", "0014")
    assert result.returncode == 0, result.stderr
    category, rule = uuid4(), uuid4()

    async def seed(connection: AsyncConnection) -> Book:
        amounts = ("-100.00", "-50.00")
        value = await book(connection, amounts, accept=False)
        await connection.execute(
            text(
                "INSERT INTO categories(id,user_id,name,name_key,kind) "
                "VALUES (:id,:owner,'Synthetic','synthetic','expense')"
            ),
            {"id": category, "owner": value.owner},
        )
        await connection.execute(
            text(
                "INSERT INTO categorization_rules(id,user_id,category_id,pattern,priority) "
                "VALUES (:id,:owner,:category,'x',10)"
            ),
            {"id": rule, "owner": value.owner, "category": category},
        )
        await accept_book(
            connection,
            value,
            amounts,
            rule_assignments={0: (category, rule), 1: (category, rule)},
        )
        await connection.execute(
            text("UPDATE categories SET archived_at=clock_timestamp() WHERE id=:id"),
            {"id": category},
        )
        return value

    value = command(database, seed, runtime=True)
    first, second = value.facts
    manual: dict[str, object] = {
        "category_origin": "manual",
        "categorization_rule_id": None,
    }

    async def assign_first(connection: AsyncConnection) -> None:
        await classify(connection, value, first, kind="set_category", changes=manual)

    command(database, assign_first, runtime=True)
    legacy_data = snapshot(database)
    result = database.alembic("upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == legacy_data

    async def assign_second(connection: AsyncConnection) -> None:
        await classify(connection, value, second, kind="set_category", changes=manual)

    with pytest.raises(DBAPIError) as failure:
        command(database, assign_second, runtime=True)
    assert getattr(failure.value.orig, "sqlstate", None) == "23514"
    assert snapshot(database) == legacy_data

    async def clear_second(connection: AsyncConnection) -> dict[str, object]:
        await classify(
            connection,
            value,
            second,
            kind="set_category",
            changes=manual | {"category_id": None},
        )
        return await transaction_snapshot(connection, second)

    after = command(database, clear_second, runtime=True)
    assert after["category_id"] is None
    assert after["category_origin"] == "manual"
    assert after["categorization_rule_id"] is None


@pytest.mark.parametrize("insert", [True, False], ids=["insert", "set_kind"])
def test_mixed_transfer_debit_guard_rejects_complete_writes(
    constraint_database: TestPostgres, insert: bool
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0012").returncode == 0
    amounts = ("-1010.00", "1000.00")

    async def seed(connection: AsyncConnection) -> Book:
        original = (
            await book(connection, ("-10.00",))
            if insert
            else await book(connection, amounts, transfer_row=True)
        )
        await confirmation(connection, original)
        return original

    original = command(database, seed, runtime=True)

    async def write_expense(connection: AsyncConnection) -> Book:
        if insert:
            return await book(
                connection,
                amounts,
                owner=original.owner,
                account=original.account,
                transfer_row=True,
                transfer_debit_kind="expense",
            )
        await classify(
            connection, original, original.facts[0], changes={"kind": "expense"}
        )
        return original

    legacy = command(database, write_expense, runtime=True)
    fact = legacy.facts[0]
    assert tuple(
        query(database, f"SELECT kind,amount FROM transactions WHERE id='{fact}'")[0]
    ) == ("expense", Decimal("-1010.00"))
    legacy_data = snapshot(database)
    legacy_functions = financial_functions(database)

    result = database.alembic("--raiseerr", "upgrade", "head")
    assert result.returncode != 0
    assert "Migration operation failed." in result.stderr
    assert database.alembic("current").stdout.strip() == "0012"
    assert snapshot(database) == legacy_data
    assert financial_functions(database) == legacy_functions

    async def repair(connection: AsyncConnection) -> None:
        await classify(connection, legacy, fact)

    command(database, repair, runtime=True)
    repaired_data = snapshot(database)
    for direction, target in (
        ("upgrade", "head"),
        ("downgrade", "0012"),
        ("upgrade", "head"),
    ):
        result = database.alembic(direction, target)
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == repaired_data
        if target == "0012":
            assert financial_functions(database) == legacy_functions

    async def refresh_confirmation(connection: AsyncConnection) -> None:
        await confirmation(connection, original)

    # The legacy insert revoked the former confirmation. Use an active one to
    # prove that a new rejected insert rolls back the revocation as well.
    if insert:
        command(database, refresh_confirmation, runtime=True)
    before_rejection = snapshot(database)
    with pytest.raises(DBAPIError) as failure:
        command(database, write_expense, runtime=True)
    error = failure.value.orig
    assert error is not None
    assert getattr(error, "sqlstate", None) == "23514"
    assert getattr(error.__cause__, "constraint_name", None) == (
        "transactions_mixed_transfer_debit_unclassified"
    )
    assert snapshot(database) == before_rejection


@pytest.mark.parametrize("defect", ["transfer", "refund"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_evidence_upgrade_rejects_committed_legacy_violations(
    constraint_database: TestPostgres, defect: str, cancelled: bool
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0009").returncode == 0

    async def seed(connection: AsyncConnection) -> None:
        value = await book(connection, ("-100.00", "30.00"))
        original, refund = value.facts
        if defect == "transfer":
            await transfer(connection, value, original, parameters_override={})
        else:
            await classify(
                connection,
                value,
                refund,
                kind="confirm_unlinked_refund",
                changes={"kind": "refund", "refund_of_transaction_id": original},
            )
        if cancelled:
            await cancel(connection, value)

    command(database, seed, runtime=True)
    data = snapshot(database)
    functions = financial_functions(database)
    sql = database.alembic("upgrade", "0009:0010", "--sql")
    assert sql.returncode == 0, sql.stderr
    raw_result = database.psql("\\set VERBOSITY verbose\n" + sql.stdout, check=False)
    assert raw_result.returncode != 0
    assert "23514" in raw_result.stderr
    result = database.alembic("--raiseerr", "upgrade", "head")
    assert result.returncode != 0
    assert "Migration operation failed." in result.stderr
    assert database.alembic("current").stdout.strip() == "0009"
    assert snapshot(database) == data
    assert financial_functions(database) == functions


def test_evidence_revision_roundtrip_preserves_legacy_import_results(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0009").returncode == 0

    async def seed(connection: AsyncConnection) -> None:
        value = await book(connection, ("-100.00", "30.00", "-50.00"))
        original, refund, outgoing = value.facts
        await transfer(connection, value, outgoing)
        await classify(
            connection,
            value,
            refund,
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": original},
        )
        link_source = await book(connection, owner=value.owner)
        fact = link_source.facts[0]
        stale = await transaction_snapshot(connection, fact)
        await linked_book(connection, link_source)
        await classify(connection, link_source, fact)
        await linked_book(connection, link_source, saved_classification=stale)

    command(database, seed, runtime=True)
    data = snapshot(database)
    functions = financial_functions(database)
    for direction, target in (
        ("upgrade", "head"),
        ("downgrade", "0009"),
        ("upgrade", "head"),
    ):
        result = database.alembic(direction, target)
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == data
        if target == "0009":
            assert financial_functions(database) == functions
        else:
            check = database.alembic("check")
            assert check.returncode == 0, check.stderr


def test_cancellation_effects_revision_preserves_existing_history(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    result = database.alembic("downgrade", "0023")
    assert result.returncode == 0, result.stderr

    async def seed(connection: AsyncConnection) -> None:
        value = await book(connection, ("-100.00", "20.00"))
        await confirmation(connection, value)
        await cancel(connection, value)

    command(database, seed, runtime=True)
    before = snapshot(database)
    functions = financial_functions(database)
    for direction, target in (
        ("upgrade", "0024"),
        ("downgrade", "0023"),
        ("upgrade", "0024"),
    ):
        result = database.alembic(direction, target)
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == before
        assert (financial_functions(database) == functions) == (target == "0023")


def test_head_metadata_trigger_timing_and_restricted_functions(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    assert database.alembic("check").returncode == 0
    assert database.alembic("upgrade", "head").returncode == 0
    rows = query(
        database,
        "SELECT tgname,tgdeferrable,tginitdeferred FROM pg_trigger WHERE NOT tgisinternal "
        "AND (tgname LIKE 'financial_%' OR tgname='transaction_refund_original_revision')",
    )
    deferred = {row[0] for row in rows if row[1] and row[2]}
    assert {
        "financial_fact_event",
        "financial_transfer_event",
        "financial_import_event",
        "financial_confirmation_event",
        "financial_action_event",
        "financial_action_transition",
        "financial_account_event",
        "financial_rule_event",
    } <= deferred
    for row in rows:
        if row[0] in (
            "financial_accept_guard",
            "financial_prepare_fact",
            "financial_fact_effects",
            "financial_guard_action",
            "financial_category_archive",
            "financial_record_refund_preview",
            "financial_refund_preview_amount",
            "financial_transaction_transition",
            "transaction_refund_original_revision",
        ):
            assert not row[1] and not row[2]
    functions = query(
        database,
        "SELECT proname,prosecdef,proconfig,has_function_privilege('financeiq_runtime',p.oid,'EXECUTE') "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND "
        "(proname LIKE 'financial_%' OR proname IN ('transaction_plan_violation',"
        "'check_transaction_refund_original_revision','check_transaction_accepted_plan',"
        "'has_transaction_action_conflict'))",
    )
    assert functions
    for name, security_definer, config, runtime_execute in functions:
        assert security_definer and "search_path=pg_catalog, pg_temp" in config
        assert runtime_execute == (name == "has_transaction_action_conflict")


def test_owner_lock_revision_preserves_history_and_trigger_contract(
    constraint_database: TestPostgres,
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0007").returncode == 0

    async def seed(connection: AsyncConnection) -> Book:
        value = await book(connection)
        await confirmation(connection, value)
        await linked_book(connection, value)
        return value

    value = command(database, seed)

    async def archive_existing_data(connection: AsyncConnection) -> None:
        category_id = uuid4()
        parameters = {"category": category_id, "owner": value.owner, "rule": uuid4()}
        await connection.execute(
            text(
                "INSERT INTO categories(id,user_id,name,name_key,kind) "
                "VALUES (:category,:owner,'Synthetic','synthetic','expense')"
            ),
            parameters,
        )
        await connection.execute(
            text(
                "INSERT INTO categorization_rules(id,user_id,category_id,pattern,priority) "
                "VALUES (:rule,:owner,:category,'x',10)"
            ),
            parameters,
        )
        await classify(
            connection,
            value,
            value.facts[0],
            kind="set_category",
            changes={"category_id": category_id, "category_origin": "manual"},
        )
        await connection.execute(
            text(
                "UPDATE categories SET archived_at=clock_timestamp() WHERE id=:category"
            ),
            parameters,
        )
        await archive_account(connection, value)

    command(database, archive_existing_data)
    data = snapshot(database)
    trigger_sql = """
        SELECT c.relname, pg_get_triggerdef(t.oid), t.tgenabled FROM pg_trigger t
        JOIN pg_class c ON c.oid=t.tgrelid
        WHERE NOT t.tgisinternal AND t.tgname<>'a_financial_owner_lock'
        ORDER BY c.relname,t.tgname
    """
    legacy_triggers = query(database, trigger_sql)
    grants_sql = """
        SELECT c.relname, a.attname, c.relacl::text, a.attacl::text
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0
        WHERE n.nspname='public' AND c.relkind='r' ORDER BY c.relname,a.attnum
    """
    legacy_grants = query(database, grants_sql)

    for target in ("0008", "0007", "0008"):
        direction = "upgrade" if target == "0008" else "downgrade"
        assert database.alembic(direction, target).returncode == 0
        assert snapshot(database) == data
        assert query(database, trigger_sql) == legacy_triggers
        assert query(database, grants_sql) == legacy_grants
        guards = query(
            database,
            """
            SELECT c.relname, t.tgtype, t.tgenabled::text, p.proname FROM pg_trigger t
            JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_proc p ON p.oid=t.tgfoid
            WHERE NOT t.tgisinternal AND t.tgname='a_financial_owner_lock'
            """,
        )
        if target == "0007":
            assert guards == []
            assert query(
                database,
                "SELECT to_regprocedure('public.lock_financial_owner(uuid)') IS NULL",
            )[0][0]
        else:
            assert len(guards) == 15
            assert {guard[0] for guard in guards} == REVISION_0006_TABLES - {
                "users",
                "auth_sessions",
            }
            # Flags for row-level BEFORE INSERT/UPDATE/DELETE.
            assert all(
                tuple(guard)[1:] == (31, "O", "guard_financial_owner_lock")
                for guard in guards
            )

    functions = query(
        database,
        """
        SELECT p.proname,p.prosecdef,p.provolatile::text,p.proconfig,
            has_function_privilege('financeiq_runtime',p.oid,'EXECUTE'),
            EXISTS(SELECT 1 FROM aclexplode(p.proacl) WHERE grantee=0 AND privilege_type='EXECUTE')
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='public' AND p.proname IN (
            'guard_financial_owner_lock','lock_financial_owner','lock_financial_import_batches'
        )
        """,
    )
    assert {row[0]: row[4] for row in functions} == {
        "guard_financial_owner_lock": False,
        "lock_financial_owner": True,
        "lock_financial_import_batches": True,
    }
    for _, definer, volatility, config, _, public_execute in functions:
        assert (
            definer
            and volatility == "v"
            and config == ["search_path=pg_catalog, pg_temp"]
        )
        assert not public_execute


@pytest.mark.parametrize("conflict", ["archived_rule", "refund_total"])
def test_owner_lock_upgrade_rejects_committed_legacy_races(
    constraint_database: TestPostgres, conflict: str
) -> None:
    database = constraint_database
    assert database.alembic("downgrade", "0007").returncode == 0

    async def reproduce() -> None:
        engine = create_engine(
            Settings(
                app_env="test",
                database_url=database.url("financeiq_runtime", sqlalchemy=True),
            )
        )
        try:
            async with engine.begin() as connection:
                value = await book(connection, ("-100.00", "60.00", "60.00"))
                category_id = uuid4()
                await connection.execute(
                    text(
                        "INSERT INTO categories(id,user_id,name,name_key,kind) "
                        "VALUES (:id,:owner,'Synthetic','synthetic','expense')"
                    ),
                    {"id": category_id, "owner": value.owner},
                )
            async with asyncio.timeout(5):
                async with engine.begin() as first, engine.begin() as second:
                    if conflict == "archived_rule":
                        await first.execute(
                            text(
                                "UPDATE categories SET archived_at=clock_timestamp() WHERE id=:id"
                            ),
                            {"id": category_id},
                        )
                        await second.execute(
                            text(
                                "INSERT INTO categorization_rules(id,user_id,category_id,pattern,priority) "
                                "VALUES (:id,:owner,:category,'x',10)"
                            ),
                            {
                                "id": uuid4(),
                                "owner": value.owner,
                                "category": category_id,
                            },
                        )
                    else:
                        changes = {
                            "kind": "refund",
                            "refund_of_transaction_id": value.facts[0],
                        }
                        await classify(
                            first,
                            value,
                            value.facts[1],
                            kind="link_refund",
                            changes=changes,
                        )
                        # Each writer validates before it can see the other's refund.
                        await first.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
                        await classify(
                            second,
                            value,
                            value.facts[2],
                            kind="link_refund",
                            changes=changes,
                        )
        finally:
            await engine.dispose()

    asyncio.run(reproduce())
    if conflict == "archived_rule":
        assert (
            query(
                database,
                """
            SELECT count(*) FROM categorization_rules r JOIN categories c
                ON c.user_id=r.user_id AND c.id=r.category_id
            WHERE r.is_active AND c.archived_at IS NOT NULL
            """,
            )[0][0]
            == 1
        )
    else:
        assert query(
            database,
            "SELECT sum(amount) FROM transactions WHERE refund_of_transaction_id IS NOT NULL",
        )[0][0] == Decimal("120.00")

    before = snapshot(database)
    result = database.alembic("--raiseerr", "upgrade", "0008")
    assert result.returncode != 0
    assert "Migration operation failed." in result.stderr
    assert snapshot(database) == before
    assert query(database, "SELECT version_num FROM alembic_version")[0][0] == "0007"
    assert not query(
        database, "SELECT 1 FROM pg_trigger WHERE tgname='a_financial_owner_lock'"
    )
    assert not query(
        database,
        """
        SELECT 1 FROM pg_proc WHERE proname IN (
            'guard_financial_owner_lock','lock_financial_owner','lock_financial_import_batches'
        )
        """,
    )


@pytest.mark.parametrize("cancelled", [False, True])
def test_populated_downgrade_and_upgrade_preserve_valid_history(
    constraint_database: TestPostgres, cancelled: bool
) -> None:
    database = constraint_database

    async def seed(connection: AsyncConnection) -> None:
        value = await book(connection, ("-100.00", "30.00"))
        await classify(
            connection,
            value,
            value.facts[1],
            kind="link_refund",
            changes={"kind": "refund", "refund_of_transaction_id": value.facts[0]},
        )
        await confirmation(connection, value)
        await confirmation(connection, value, balance=True)
        if cancelled:
            await cancel(connection, value)

    command(database, seed)
    before = snapshot(database)
    for _ in range(2):
        assert database.alembic("downgrade", "0006").returncode == 0
        assert snapshot(database) == before
        assert not query(
            database, "SELECT 1 FROM pg_proc WHERE proname='financial_prepare_fact'"
        )
        result = database.alembic("upgrade", "head")
        assert result.returncode == 0, result.stderr
        assert snapshot(database) == before
        assert database.alembic("check").returncode == 0


@pytest.mark.parametrize(
    "incompatible",
    [
        "missing_evidence",
        "orphan_fact",
        "active_rule_on_archive",
        "wrong_version",
        "invalid_audit_state",
        "wrong_confirmation",
        "late_link_to_cancelled_fact",
    ],
)
def test_incompatible_legacy_history_aborts_upgrade_atomically(
    constraint_database: TestPostgres, incompatible: str
) -> None:
    database = constraint_database
    cancelled_original: Book | None = None
    if incompatible == "late_link_to_cancelled_fact":

        async def cancelled_history(connection: AsyncConnection) -> Book:
            value = await book(connection)
            await cancel(connection, value)
            return value

        cancelled_original = command(database, cancelled_history)
    if incompatible in ("wrong_version", "wrong_confirmation"):

        async def valid_history(connection: AsyncConnection) -> None:
            value = await book(connection)
            if incompatible == "wrong_confirmation":
                await confirmation(connection, value)

        command(database, valid_history)
    assert database.alembic("downgrade", "0006").returncode == 0
    if incompatible in ("missing_evidence", "orphan_fact"):
        from tests.integration.test_imports import accept, seed
        from tests.integration.test_transactions import create_fact

        async def invalid(connection: AsyncConnection) -> None:
            if incompatible == "missing_evidence":
                value = await seed(connection)
                await accept(connection, value)
            else:
                await create_fact(connection)

        command(database, invalid)
    elif incompatible == "wrong_version":
        database.psql(
            "SET ROLE financeiq_migrator; UPDATE accounts SET facts_version=0;"
        )
    elif incompatible == "wrong_confirmation":
        database.psql(
            "SET ROLE financeiq_migrator; UPDATE financial_actions SET details=jsonb_set(details,'{accepted_plan,parameters,start_date}','\"2026-09-01\"') WHERE action_type='confirm_history';"
        )
    elif incompatible == "invalid_audit_state":

        async def invalid_audit(connection: AsyncConnection) -> None:
            value = await book(connection, audit=False)
            await connection.execute(
                text(
                    "INSERT INTO financial_action_transactions(id,user_id,action_id,transaction_id,before_state,after_state) VALUES (:id,:owner,:action,:fact,'{}','{}')"
                ),
                {
                    "id": uuid4(),
                    "owner": value.owner,
                    "action": value.action,
                    "fact": value.facts[0],
                },
            )
            await connection.execute(
                text("UPDATE accounts SET facts_version=1 WHERE id=:id"),
                {"id": value.account},
            )

        command(database, invalid_audit)
    elif incompatible == "late_link_to_cancelled_fact":
        assert cancelled_original is not None

        async def born_cancelled(connection: AsyncConnection) -> None:
            assert cancelled_original is not None
            linked = await linked_book(connection, cancelled_original)
            await cancel(connection, linked)

        command(database, born_cancelled)
    else:

        async def invalid_rule(connection: AsyncConnection) -> None:
            value = await book(connection, accept=False)
            await connection.execute(
                text(
                    "INSERT INTO categories(id,user_id,name,name_key,kind,archived_at) VALUES (:id,:owner,'Archived','archived','expense',now())"
                ),
                {"id": value.action, "owner": value.owner},
            )
            await connection.execute(
                text(
                    "INSERT INTO categorization_rules(id,user_id,category_id,pattern,priority) VALUES (:id,:owner,:id,'x',1)"
                ),
                {"id": value.action, "owner": value.owner},
            )

        command(database, invalid_rule)
    before = snapshot(database)
    result = database.alembic("--raiseerr", "upgrade", "head")
    assert result.returncode != 0
    assert "Migration operation failed." in result.stderr
    assert snapshot(database) == before
    assert query(database, "SELECT version_num FROM alembic_version")[0][0] == "0006"
    assert not query(
        database, "SELECT 1 FROM pg_proc WHERE proname='financial_prepare_fact'"
    )
    assert not query(
        database,
        "SELECT 1 FROM pg_constraint WHERE conname='ck_financial_actions_evidence_v1'",
    )
