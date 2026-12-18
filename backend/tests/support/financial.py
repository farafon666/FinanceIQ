"""Complete synthetic financial commands; no bypass of production guards."""

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from financeiq.shared.financial_evidence import ActionEvidence


@dataclass(frozen=True)
class Book:
    owner: UUID
    account: UUID
    batch: UUID
    attempt: UUID
    action: UUID
    facts: tuple[UUID, ...]
    movements: tuple[UUID, ...]


async def action(
    connection: AsyncConnection,
    owner: UUID,
    kind: str,
    *,
    identity: UUID | None = None,
    account: UUID | None = None,
    attempt: UUID | None = None,
    parameters: dict[str, object] | None = None,
    result: dict[str, object] | None = None,
    consents: list[str] | None = None,
    reason: str | None = None,
) -> tuple[UUID, dict[str, object]]:
    identity = identity or uuid4()
    details = ActionEvidence.model_validate(
        {
            "accepted_plan": {
                "user_id": str(owner),
                "action_type": kind,
                "account_id": str(account) if account else None,
                "source_attempt_id": str(attempt) if attempt else None,
                "parameters": parameters or {},
                "consents": consents or [],
            },
            "result": result or {},
        }
    ).model_dump(mode="json")
    await connection.execute(
        text(
            "INSERT INTO financial_actions(id,user_id,request_id,action_type,account_id,"
            "source_attempt_id,plan_version,plan_digest,reason,details) VALUES "
            "(:id,:owner,:id,:kind,:account,:attempt,1,:digest,:reason,CAST(:details AS jsonb))"
        ),
        {
            "id": identity,
            "owner": owner,
            "kind": kind,
            "account": account,
            "attempt": attempt,
            "digest": b"e" * 32,
            "reason": reason,
            "details": json.dumps(details),
        },
    )
    return identity, details


async def snapshot(connection: AsyncConnection, fact: UUID) -> dict[str, object]:
    value = await connection.scalar(
        text(
            "SELECT to_jsonb(t) - ARRAY['id','user_id','created_at','account_id',"
            "'source_movement_id','occurred_on','amount','description'] FROM transactions t WHERE id=:id"
        ),
        {"id": fact},
    )
    assert isinstance(value, dict)
    return value


async def item(
    connection: AsyncConnection,
    owner: UUID,
    action_id: UUID,
    fact: UUID,
    before: dict[str, object],
) -> None:
    after = await snapshot(connection, fact)
    await connection.execute(
        text(
            "INSERT INTO financial_action_transactions(id,user_id,action_id,transaction_id,"
            "before_state,after_state) VALUES (:id,:owner,:action,:fact,CAST(:before AS jsonb),CAST(:after AS jsonb))"
        ),
        {
            "id": uuid4(),
            "owner": owner,
            "action": action_id,
            "fact": fact,
            "before": json.dumps(before),
            "after": json.dumps(after),
        },
    )


async def book(
    connection: AsyncConnection,
    amounts: tuple[str, ...] = ("-100.00",),
    *,
    owner: UUID | None = None,
    account: UUID | None = None,
    accept: bool = True,
    batch: UUID | None = None,
    number: int = 1,
    occurred_on: str = "2026-10-01",
    before_accept: str | None = None,
    audit: bool = True,
    result_overrides: dict[str, object] | None = None,
    transfer_row: bool = False,
    transfer_debit_kind: str = "unclassified",
    linked_incoming: Book | None = None,
    rule_assignments: dict[int, tuple[UUID, UUID]] | None = None,
) -> Book:
    if owner is None:
        owner = uuid4()
        await connection.execute(
            text(
                "INSERT INTO users(id,email,password_hash,timezone) VALUES (:id,:email,'synthetic','UTC')"
            ),
            {"id": owner, "email": f"{owner}@example.test"},
        )
    if account is None:
        account = uuid4()
        await connection.execute(
            text(
                "INSERT INTO accounts(id,user_id,name,currency_code) VALUES (:id,:owner,'Synthetic','RUB')"
            ),
            {"id": account, "owner": owner},
        )
    if batch is None:
        batch = uuid4()
        await connection.execute(
            text(
                "INSERT INTO import_batches(id,user_id,source_code,format_code,file_sha256,byte_size) "
                "VALUES (:id,:owner,'money_manager','money_manager_xlsx_v1',:hash,100)"
            ),
            {"id": batch, "owner": owner, "hash": hashlib.sha256(batch.bytes).digest()},
        )
    attempt, action_id, mapping = uuid4(), uuid4(), uuid4()
    facts = tuple(uuid4() for _ in amounts)
    movements = tuple(uuid4() for _ in amounts)
    await connection.execute(
        text(
            "INSERT INTO import_attempts(id,user_id,batch_id,attempt_number,received_at,expires_at,parser_version) "
            "VALUES (:id,:owner,:batch,:number,'2026-10-01 00:00Z','2026-10-02 00:00Z','synthetic_v1')"
        ),
        {"id": attempt, "owner": owner, "batch": batch, "number": number},
    )
    await connection.execute(
        text(
            "INSERT INTO import_account_mappings(id,user_id,attempt_id,source_account_name,account_id) "
            "VALUES (:id,:owner,:attempt,'Synthetic',:account)"
        ),
        {"id": mapping, "owner": owner, "attempt": attempt, "account": account},
    )
    incoming_account = None
    rows: tuple[UUID, ...]
    sides: tuple[str, ...]
    mappings: tuple[UUID, ...]
    accounts: tuple[UUID, ...]
    if transfer_row:
        assert len(amounts) == 2
        incoming_mapping = uuid4()
        if linked_incoming is None:
            incoming_account = uuid4()
            await connection.execute(
                text(
                    "INSERT INTO accounts(id,user_id,name,currency_code) "
                    "VALUES (:id,:owner,'Synthetic destination','RUB')"
                ),
                {"id": incoming_account, "owner": owner},
            )
        else:
            incoming_account = linked_incoming.account
            facts = (facts[0], linked_incoming.facts[0])
        await connection.execute(
            text(
                "INSERT INTO import_account_mappings(id,user_id,attempt_id,source_account_name,account_id) "
                "VALUES (:id,:owner,:attempt,'Synthetic destination',:account)"
            ),
            {
                "id": incoming_mapping,
                "owner": owner,
                "attempt": attempt,
                "account": incoming_account,
            },
        )
        row = uuid4()
        rows = (row, row)
        sides = ("outgoing", "incoming")
        mappings = (mapping, incoming_mapping)
        accounts = (account, incoming_account)
    else:
        rows = tuple(uuid4() for _ in amounts)
        sides = ("single",) * len(amounts)
        mappings = (mapping,) * len(amounts)
        accounts = (account,) * len(amounts)

    for index, (row, amount) in enumerate(zip(rows, amounts, strict=True)):
        if transfer_row and index == 1:
            break
        sheet = "Расходы" if Decimal(amount) < 0 else "Доходы"
        await connection.execute(
            text(
                "INSERT INTO import_rows(id,user_id,attempt_id,sheet_name,row_number,source_values) "
                "VALUES (:id,:owner,:attempt,:sheet,:number,'{}')"
            ),
            {
                "id": row,
                "owner": owner,
                "attempt": attempt,
                "sheet": "Переводы" if transfer_row else sheet,
                "number": index + 3,
            },
        )
    for movement, row, amount, side, mapped, target in zip(
        movements, rows, amounts, sides, mappings, accounts, strict=True
    ):
        await connection.execute(
            text(
                "INSERT INTO import_movements(id,user_id,attempt_id,row_id,mapping_id,side,account_id,"
                "occurred_on,amount,source_comment,fingerprint) VALUES "
                "(:id,:owner,:attempt,:row,:mapping,:side,:account,:day,:amount,'',:fingerprint)"
            ),
            {
                "id": movement,
                "owner": owner,
                "attempt": attempt,
                "row": row,
                "mapping": mapped,
                "side": side,
                "account": target,
                "amount": Decimal(amount),
                "fingerprint": b"f" * 32,
                "day": date.fromisoformat(occurred_on),
            },
        )
    value = Book(owner, account, batch, attempt, action_id, facts, movements)
    if accept:
        await accept_book(
            connection,
            value,
            amounts,
            occurred_on=occurred_on,
            before_accept=before_accept,
            audit=audit,
            result_overrides=result_overrides,
            incoming_account=incoming_account,
            transfer_debit_kind=transfer_debit_kind,
            link_incoming=linked_incoming is not None,
            rule_assignments=rule_assignments,
        )
    return value


async def accept_book(
    connection: AsyncConnection,
    value: Book,
    amounts: tuple[str, ...] = ("-100.00",),
    *,
    occurred_on: str = "2026-10-01",
    before_accept: str | None = None,
    audit: bool = True,
    result_overrides: dict[str, object] | None = None,
    incoming_account: UUID | None = None,
    transfer_debit_kind: str = "unclassified",
    link_incoming: bool = False,
    rule_assignments: dict[int, tuple[UUID, UUID]] | None = None,
) -> None:
    owner, account, attempt, action_id = (
        value.owner,
        value.account,
        value.attempt,
        value.action,
    )
    facts, movements = value.facts, value.movements
    if incoming_account is None:
        source_row_count = len(amounts)
        accounts = (account,) * len(amounts)
        kinds = tuple(
            "expense" if Decimal(amount) < 0 else "income" for amount in amounts
        )
    else:
        source_row_count = 1
        accounts = (account, incoming_account)
        kinds = (transfer_debit_kind, "unclassified")
    linked_fact = facts[-1] if link_incoming else None
    assignments = [
        (rule_assignments or {}).get(index, (None, None)) for index in range(len(facts))
    ]
    results = [
        {
            "movement_id": str(movement),
            "transaction_id": str(fact),
            "decision": "link" if fact == linked_fact else "insert",
        }
        for fact, movement in zip(facts, movements, strict=True)
    ]
    parameters: dict[str, object] = {
        "parse_complete": True,
        "errors": [],
        "pending": [],
        "movements": results,
    }
    result: dict[str, object] = {
        "movements": results,
        "source_row_count": source_row_count,
        "movement_count": len(amounts),
        "transaction_ids": [str(fact) for fact in facts if fact != linked_fact],
        "classifications": [
            {
                "transaction_id": str(fact),
                "state": await snapshot(connection, fact)
                if fact == linked_fact
                else {
                    "kind": kind,
                    "category_id": str(category) if category else None,
                    "category_origin": "rule" if rule else "none",
                    "categorization_rule_id": str(rule) if rule else None,
                    "refund_of_transaction_id": None,
                    "refund_action_id": None,
                    "last_action_id": str(action_id),
                    "revision": 1,
                    "cancelled_by_id": None,
                },
            }
            for fact, kind, (category, rule) in zip(
                facts, kinds, assignments, strict=True
            )
        ],
        "facts": [
            {
                "transaction_id": str(f),
                "account_id": str(target),
                "occurred_on": occurred_on,
            }
            for f, target in zip(facts, accounts, strict=True)
            if f != linked_fact
        ],
    }
    result |= result_overrides or {}
    _, details = await action(
        connection,
        owner,
        "import_confirm",
        identity=action_id,
        attempt=attempt,
        parameters=parameters,
        result=result,
    )
    for amount, fact, movement, target, kind, (category, rule) in zip(
        amounts, facts, movements, accounts, kinds, assignments, strict=True
    ):
        await connection.execute(
            text(
                "UPDATE import_movements SET decision=:decision,result_transaction_id=:fact WHERE id=:movement"
            ),
            {
                "decision": "link" if fact == linked_fact else "insert",
                "fact": fact,
                "movement": movement,
            },
        )
        if fact == linked_fact:
            continue
        await connection.execute(
            text(
                "INSERT INTO transactions(id,user_id,account_id,source_movement_id,occurred_on,amount,"
                "description,kind,category_id,category_origin,categorization_rule_id,last_action_id) "
                "VALUES (:id,:owner,:account,:movement,:day,:amount,'',:kind,:category,:origin,:rule,:action)"
            ),
            {
                "id": fact,
                "owner": owner,
                "account": target,
                "movement": movement,
                "amount": Decimal(amount),
                "kind": kind,
                "category": category,
                "origin": "rule" if rule else "none",
                "rule": rule,
                "action": action_id,
                "day": date.fromisoformat(occurred_on),
            },
        )
        if audit:
            await item(connection, owner, action_id, fact, {})
    await connection.execute(
        text(
            "UPDATE import_attempts SET status='preview',excel_date_system='1900',preview_digest=:digest,"
            "preview_plan=CAST(:plan AS jsonb),source_row_count=:rows,movement_count=:count WHERE id=:id"
        ),
        {
            "id": attempt,
            "digest": b"e" * 32,
            "plan": json.dumps(details["accepted_plan"]),
            "rows": source_row_count,
            "count": len(amounts),
        },
    )
    if before_accept:
        await connection.execute(
            text(before_accept),
            {
                "attempt": attempt,
                "movement": movements[0],
                "fact": facts[0],
                "account": account,
                "action": action_id,
            },
        )
    await connection.execute(
        text(
            "UPDATE import_attempts SET status='accepted',accepted_action_id=:action,preview_plan=NULL WHERE id=:id"
        ),
        {"id": attempt, "action": action_id},
    )


async def refund_parameters(
    connection: AsyncConnection,
    fact: UUID,
    kind: str,
    changes: dict[str, object],
) -> dict[str, object]:
    async def summary(identity: object) -> dict[str, object] | None:
        if identity is None:
            return None
        row = (
            await connection.execute(
                text(
                    "SELECT original.account_id,original.occurred_on,original.amount,original.revision, "
                    "abs(original.amount)-coalesce((SELECT sum(abs(refund.amount)) FROM transactions refund "
                    "WHERE refund.user_id=original.user_id AND refund.refund_of_transaction_id=original.id "
                    "AND refund.cancelled_by_id IS NULL AND refund.id<>:refund),0) AS available "
                    "FROM transactions original WHERE original.id=:id"
                ),
                {"id": UUID(str(identity)), "refund": fact},
            )
        ).one_or_none()
        if row is None:
            return None
        return {
            "id": str(identity),
            "account_id": str(row.account_id),
            "occurred_on": str(row.occurred_on),
            "amount": str(row.amount),
            "revision": row.revision,
            "available_amount": str(row.available),
        }

    def classification(state: dict[str, object]) -> dict[str, object]:
        return {
            "kind": state["kind"],
            "category_origin": state["category_origin"],
            "refund_warning": "unverified_limit"
            if state["kind"] == "refund" and state["refund_of_transaction_id"] is None
            else None,
        } | {
            key: str(state[key]) if state[key] is not None else None
            for key in (
                "category_id",
                "refund_of_transaction_id",
                "categorization_rule_id",
            )
        }

    before = await snapshot(connection, fact)
    after = before | changes
    original = after["refund_of_transaction_id"]
    choice: dict[str, object]
    if kind == "link_refund":
        choice = {"operation": "link", "original_transaction_id": str(original)}
        inherited = await connection.scalar(
            text("SELECT category_id FROM transactions WHERE id=:id"), {"id": original}
        )
        after |= {"category_origin": "inherited", "category_id": inherited}
    elif kind == "unlink_refund":
        choice = {"operation": "unlink"}
    else:
        choice = {
            "operation": "confirm_unlinked",
            "category_id": classification(after)["category_id"],
        }
    account, occurred_on, amount = (
        await connection.execute(
            text("SELECT account_id,occurred_on,amount FROM transactions WHERE id=:id"),
            {"id": fact},
        )
    ).one()
    return {
        "request": {"transaction_id": str(fact), "choice": choice},
        "effects": {
            "id": str(fact),
            "revision": before["revision"],
            "account_id": str(account),
            "occurred_on": str(occurred_on),
            "amount": str(amount),
            "before": classification(before),
            "after": classification(after),
            "current_original": await summary(before["refund_of_transaction_id"]),
            "proposed_original": await summary(original),
            "required_consents": [],
        },
        "historical_original": None,
    }


async def classify(
    connection: AsyncConnection,
    value: Book,
    fact: UUID,
    *,
    kind: str = "set_kind",
    changes: dict[str, object] | None = None,
    consents: list[str] | None = None,
    parameters: dict[str, object] | None = None,
) -> UUID:
    before = await snapshot(connection, fact)
    changes = changes or {"kind": "unclassified"}
    identity = uuid4()
    if changes.get("kind") == "refund":
        changes = changes | {"refund_action_id": identity}
    if parameters is None and kind == "set_category":
        category = changes.get("category_id", before["category_id"])
        parameters = {
            "transaction_id": str(fact),
            "category_id": str(category) if category is not None else None,
            "expected_revision": before["revision"],
        }
    elif parameters is None and kind == "set_kind":
        parameters = {
            "transaction_id": str(fact),
            "expected_revision": before["revision"],
            "kind": changes.get("kind", before["kind"]),
            "clear_category": False,
        }
    elif parameters is None and kind in (
        "link_refund",
        "unlink_refund",
        "confirm_unlinked_refund",
    ):
        parameters = await refund_parameters(connection, fact, kind, changes)
        request = parameters["request"]
        assert isinstance(request, dict)
        request["consents"] = consents or []
    await action(
        connection,
        value.owner,
        kind,
        identity=identity,
        result={"transaction_ids": [str(fact)]},
        consents=consents,
        parameters=parameters,
    )
    await connection.execute(
        text(
            "UPDATE transactions SET "
            + ",".join(f"{key}=:{key}" for key in changes)
            + ",last_action_id=:action WHERE id=:id"
        ),
        changes | {"id": fact, "action": identity},
    )
    await item(connection, value.owner, identity, fact, before)
    return identity


async def transfer(
    connection: AsyncConnection,
    value: Book,
    outgoing: UUID | None,
    incoming: UUID | None = None,
    *,
    consents: list[str] | None = None,
    parameters_override: dict[str, object] | None = None,
) -> UUID:
    identity, action_id = uuid4(), uuid4()
    sides = [side for side in (outgoing, incoming) if side is not None]
    if parameters_override is None:
        primary, *others = sides
        primary_state = await snapshot(connection, primary)
        counterpart = None
        if others:
            other_state = await snapshot(connection, others[0])
            counterpart = {
                "transaction_id": str(others[0]),
                "expected_revision": other_state["revision"],
            }
        parameters_override = {
            "request": {
                "transaction_id": str(primary),
                "expected_revision": primary_state["revision"],
                "counterpart": counterpart,
                "clear_categories": False,
            },
            "transfer_links": [
                {
                    "id": str(identity),
                    "outgoing_transaction_id": str(outgoing) if outgoing else None,
                    "incoming_transaction_id": str(incoming) if incoming else None,
                }
            ],
        }
    await action(
        connection,
        value.owner,
        "confirm_transfer",
        identity=action_id,
        parameters=parameters_override,
        result={"transaction_ids": [str(side) for side in sides]},
        consents=["own_accounts"] if consents is None else consents,
    )
    await write_transfer_link(
        connection, value, action_id, identity, outgoing, incoming
    )
    return identity


async def write_transfer_link(
    connection: AsyncConnection,
    value: Book,
    action_id: UUID,
    identity: UUID,
    outgoing: UUID | None,
    incoming: UUID | None,
) -> None:
    await connection.execute(
        text(
            "INSERT INTO transfer_links(id,user_id,outgoing_transaction_id,incoming_transaction_id,confirmation_action_id) "
            "VALUES (:id,:owner,:outgoing,:incoming,:action)"
        ),
        {
            "id": identity,
            "owner": value.owner,
            "outgoing": outgoing,
            "incoming": incoming,
            "action": action_id,
        },
    )
    for side in (outgoing, incoming):
        if side is None:
            continue
        before = await snapshot(connection, side)
        await connection.execute(
            text(
                "UPDATE transactions SET kind='transfer',category_id=NULL,category_origin='none',"
                "categorization_rule_id=NULL,last_action_id=:action WHERE id=:id"
            ),
            {"id": side, "action": action_id},
        )
        await item(connection, value.owner, action_id, side, before)


async def transfer_change_parameters(
    connection: AsyncConnection,
    old_link_id: UUID,
    target: UUID,
    counterpart: UUID | None = None,
    new_link_id: UUID | None = None,
) -> dict[str, object]:
    outgoing, incoming = (
        await connection.execute(
            text(
                "SELECT outgoing_transaction_id,incoming_transaction_id FROM transfer_links WHERE id=:id"
            ),
            {"id": old_link_id},
        )
    ).one()

    def link(
        identity: UUID, debit: UUID | None, credit: UUID | None
    ) -> dict[str, str | None]:
        return {
            "id": str(identity),
            "outgoing_transaction_id": str(debit) if debit else None,
            "incoming_transaction_id": str(credit) if credit else None,
        }

    proposed_outgoing, proposed_incoming = None, None
    links: list[dict[str, str | None]] = []
    if new_link_id is not None:
        proposed_outgoing, proposed_incoming = (
            (target, counterpart) if target == outgoing else (counterpart, target)
        )
        links.append(link(new_link_id, proposed_outgoing, proposed_incoming))
    affected = []
    for identity in sorted(
        {side for side in (outgoing, incoming, counterpart) if side is not None}
    ):
        row = (
            await connection.execute(
                text(
                    "SELECT account_id,occurred_on,amount,revision,kind,category_id FROM transactions WHERE id=:id"
                ),
                {"id": identity},
            )
        ).one()
        affected.append(
            {
                "id": str(identity),
                "revision": row.revision,
                "account_id": str(row.account_id),
                "occurred_on": str(row.occurred_on),
                "amount": str(row.amount),
                "before_kind": row.kind,
                "after_kind": "transfer"
                if identity in (proposed_outgoing, proposed_incoming)
                else "unclassified",
                "before_category_id": str(row.category_id) if row.category_id else None,
                "after_category_id": None,
            }
        )
    return {
        "ended_transfer_link_id": str(old_link_id),
        "transfer_links": links,
        "request": {
            "transaction_id": str(target),
            "counterpart_transaction_id": str(counterpart) if counterpart else None,
            "own_accounts": counterpart is not None,
            "clear_categories": False,
        },
        "effects": {
            "ended_link": link(old_link_id, outgoing, incoming),
            "proposed_outgoing_id": str(proposed_outgoing)
            if proposed_outgoing
            else None,
            "proposed_incoming_id": str(proposed_incoming)
            if proposed_incoming
            else None,
            "affected": affected,
        },
    }


async def confirm_transfers_in_one_action(
    connection: AsyncConnection, value: Book, *, write_second: bool = True
) -> UUID:
    first, second = value.facts
    outgoing_ids = (first, second)
    link_ids = (uuid4(), uuid4())
    written_sides = outgoing_ids if write_second else (first,)
    action_id, _ = await action(
        connection,
        value.owner,
        "confirm_transfer",
        account=value.account,
        parameters={
            "request": {
                "transaction_id": str(first),
                "expected_revision": 1,
                "counterpart": None,
                "clear_categories": False,
            },
            "transfer_links": [
                {
                    "id": str(link_id),
                    "outgoing_transaction_id": str(outgoing),
                    "incoming_transaction_id": None,
                }
                for link_id, outgoing in zip(link_ids, outgoing_ids, strict=True)
            ],
        },
        result={"transaction_ids": [str(side) for side in written_sides]},
        consents=["own_accounts"],
    )
    for link_id, outgoing in zip(link_ids, written_sides, strict=False):
        await write_transfer_link(connection, value, action_id, link_id, outgoing, None)
    return action_id


async def confirmation(
    connection: AsyncConnection,
    value: Book,
    *,
    balance: bool = False,
    start: str = "2026-10-01",
    end: str = "2026-10-01",
) -> UUID:
    identity = uuid4()
    version = await connection.scalar(
        text("SELECT facts_version FROM accounts WHERE id=:id"), {"id": value.account}
    )
    parameters: dict[str, object] = {"confirmation_id": str(identity)}
    if balance:
        parameters |= {"balance_date": start, "balance": "0.00"}
    else:
        parameters |= {
            "start_date": start,
            "end_date": end,
            "observed_facts_version": version,
            "observed_facts_digest": (b"h" * 32).hex(),
        }
    action_id, _ = await action(
        connection,
        value.owner,
        "confirm_balance" if balance else "confirm_history",
        account=value.account,
        parameters=parameters,
        result={"confirmation_id": str(identity)},
        consents=["eod_balance" if balance else "history_complete"],
    )
    columns = (
        "balance_date,balance"
        if balance
        else "start_date,end_date,observed_facts_version,observed_facts_digest"
    )
    expressions = ":start,0" if balance else ":start,:end,:version,:digest"
    table = "balance_confirmations" if balance else "history_confirmations"
    await connection.execute(
        text(
            f"INSERT INTO {table}(id,user_id,account_id,confirmation_action_id,{columns}) "
            f"VALUES (:id,:owner,:account,:action,{expressions})"
        ),
        {
            "id": identity,
            "owner": value.owner,
            "account": value.account,
            "action": action_id,
            "start": date.fromisoformat(start),
            "end": date.fromisoformat(end),
            "version": version,
            "digest": b"h" * 32,
        },
    )
    return identity


async def cancel(
    connection: AsyncConnection,
    value: Book,
    *,
    reason: str | None = "Synthetic correction",
) -> UUID:
    excluded = list(
        (
            await connection.execute(
                text(
                    "SELECT result_transaction_id FROM import_movements WHERE attempt_id=:id AND decision='insert' ORDER BY id"
                ),
                {"id": value.attempt},
            )
        ).scalars()
    )
    preserved = list(
        (
            await connection.execute(
                text(
                    "SELECT result_transaction_id FROM import_movements WHERE attempt_id=:id AND decision='link' ORDER BY id"
                ),
                {"id": value.attempt},
            )
        ).scalars()
    )
    facts_json = await connection.scalar(
        text(
            "SELECT coalesce(jsonb_agg(jsonb_build_object('transaction_id',t.id,'account_id',t.account_id,"
            "'occurred_on',t.occurred_on)),'[]') FROM transactions t JOIN import_movements m "
            "ON m.id=t.source_movement_id WHERE m.attempt_id=:id"
        ),
        {"id": value.attempt},
    )
    before = {fact: await snapshot(connection, fact) for fact in excluded}
    identity = uuid4()
    action_id, _ = await action(
        connection,
        value.owner,
        "import_cancel",
        attempt=value.attempt,
        parameters={"excluded_ids": [str(fact) for fact in excluded]},
        result={
            "excluded_ids": [str(fact) for fact in excluded],
            "preserved_link_ids": [str(fact) for fact in preserved],
            "facts": facts_json,
            "transaction_ids": [str(fact) for fact in excluded],
        },
        reason=reason,
    )
    await connection.execute(
        text(
            "INSERT INTO import_cancellations(id,user_id,attempt_id,action_id) VALUES (:id,:owner,:attempt,:action)"
        ),
        {
            "id": identity,
            "owner": value.owner,
            "attempt": value.attempt,
            "action": action_id,
        },
    )
    await connection.execute(
        text(
            "UPDATE transfer_links SET cancelled_by_id=:id WHERE user_id=:owner AND ended_by_action_id IS NULL "
            "AND cancelled_by_id IS NULL AND (outgoing_transaction_id=ANY(CAST(:facts AS uuid[])) OR incoming_transaction_id=ANY(CAST(:facts AS uuid[]))) "
            "AND (outgoing_transaction_id IS NULL OR outgoing_transaction_id=ANY(CAST(:facts AS uuid[]))) "
            "AND (incoming_transaction_id IS NULL OR incoming_transaction_id=ANY(CAST(:facts AS uuid[])))"
        ),
        {"id": identity, "owner": value.owner, "facts": excluded},
    )
    for fact in excluded:
        await connection.execute(
            text(
                "UPDATE transactions SET cancelled_by_id=:cancel,last_action_id=:action WHERE id=:id"
            ),
            {"id": fact, "cancel": identity, "action": action_id},
        )
        await item(connection, value.owner, action_id, fact, before[fact])
    return identity


async def linked_book(
    connection: AsyncConnection,
    original: Book,
    *,
    transfer_pair: tuple[UUID, UUID] | None = None,
    saved_classification: dict[str, object] | None = None,
) -> Book:
    stage = await book(
        connection, owner=original.owner, account=original.account, accept=False
    )
    fact = original.facts[0]
    await connection.execute(
        text(
            "UPDATE import_movements SET decision='link',result_transaction_id=:fact,"
            "amount=t.amount,occurred_on=t.occurred_on,source_comment='different source comment' "
            "FROM transactions t WHERE import_movements.id=:id AND t.id=:fact"
        ),
        {"fact": fact, "id": stage.movements[0]},
    )
    movements = [
        {
            "movement_id": str(stage.movements[0]),
            "transaction_id": str(fact),
            "decision": "link",
        }
    ]
    parameters: dict[str, object] = {
        "parse_complete": True,
        "errors": [],
        "pending": [],
        "movements": movements,
    }
    classification = await snapshot(connection, fact)
    link = uuid4()
    if transfer_pair:
        revision = classification["revision"]
        assert isinstance(revision, int)
        classification |= {
            "kind": "transfer",
            "last_action_id": str(stage.action),
            "revision": revision + 1,
        }
        parameters["transfer_links"] = [
            {
                "id": str(link),
                "outgoing_transaction_id": str(transfer_pair[0]),
                "incoming_transaction_id": str(transfer_pair[1]),
            }
        ]
    _, details = await action(
        connection,
        stage.owner,
        "import_confirm",
        identity=stage.action,
        attempt=stage.attempt,
        parameters=parameters,
        consents=["own_accounts"] if transfer_pair else [],
        result={
            "movements": movements,
            "source_row_count": 1,
            "movement_count": 1,
            "facts": [],
            "classifications": [
                {
                    "transaction_id": str(fact),
                    "state": classification
                    if saved_classification is None
                    else saved_classification,
                }
            ],
            "transaction_ids": [str(side) for side in transfer_pair]
            if transfer_pair
            else [],
        },
    )
    if transfer_pair:
        for side in transfer_pair:
            before = await snapshot(connection, side)
            await connection.execute(
                text(
                    "UPDATE transactions SET kind='transfer',last_action_id=:action WHERE id=:id"
                ),
                {"id": side, "action": stage.action},
            )
            await item(connection, stage.owner, stage.action, side, before)
        await connection.execute(
            text(
                "INSERT INTO transfer_links(id,user_id,outgoing_transaction_id,incoming_transaction_id,confirmation_action_id) VALUES (:id,:owner,:outgoing,:incoming,:action)"
            ),
            {
                "id": link,
                "owner": stage.owner,
                "outgoing": transfer_pair[0],
                "incoming": transfer_pair[1],
                "action": stage.action,
            },
        )
    await connection.execute(
        text(
            "UPDATE import_attempts SET status='preview',excel_date_system='1900',preview_digest=:digest,"
            "preview_plan=CAST(:plan AS jsonb),source_row_count=1,movement_count=1 WHERE id=:id"
        ),
        {
            "id": stage.attempt,
            "digest": b"e" * 32,
            "plan": json.dumps(details["accepted_plan"]),
        },
    )
    await connection.execute(
        text(
            "UPDATE import_attempts SET status='accepted',accepted_action_id=:action,preview_plan=NULL WHERE id=:id"
        ),
        {"id": stage.attempt, "action": stage.action},
    )
    return Book(
        stage.owner,
        stage.account,
        stage.batch,
        stage.attempt,
        stage.action,
        (fact,),
        stage.movements,
    )


async def archive_account(
    connection: AsyncConnection, value: Book, *, restore: bool = False
) -> UUID:
    before = await connection.scalar(
        text("SELECT to_jsonb(archived_at) FROM accounts WHERE id=:id"),
        {"id": value.account},
    )
    after = (
        None
        if restore
        else await connection.scalar(text("SELECT to_jsonb(clock_timestamp())"))
    )
    identity, _ = await action(
        connection,
        value.owner,
        "restore_account" if restore else "archive_account",
        account=value.account,
        parameters={"before_archived_at": before, "after_archived_at": after},
        result={"account_id": str(value.account), "archived_at": after},
    )
    await connection.execute(
        text(
            "UPDATE accounts SET archived_at=CAST(:after AS timestamptz) WHERE id=:id"
        ),
        {
            "id": value.account,
            "after": datetime.fromisoformat(after) if after else None,
        },
    )
    return identity
