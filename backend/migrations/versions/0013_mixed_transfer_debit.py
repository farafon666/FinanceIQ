"""Keep a debit from an unequal source transfer row unclassified."""

from pathlib import Path
from runpy import run_path
from typing import cast

from alembic import op

revision: str = "0013"
down_revision: str = "0012"
branch_labels: str | None = None
depends_on: str | None = None


def _lock_tables() -> None:
    previous = run_path(
        str(Path(__file__).with_name("0008_financial_owner_locking.py"))
    )
    tables = cast("tuple[str, ...]", previous["FINANCIAL_TABLES"])
    names = ", ".join(f"public.{table}" for table in tables)
    op.execute(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE")


def _replace_fact_event(*, upgrade: bool) -> None:
    # 0007 still defines this trigger function at 0012.
    previous = run_path(str(Path(__file__).with_name("0007_financial_constraints.py")))
    functions = cast("dict[str, tuple[str, str]]", previous["FUNCTIONS"])
    arguments, body = functions["financial_fact_event"]
    if upgrade:
        check = "    PERFORM public.financial_check_transaction(NEW.user_id,NEW.id);"
        if body.count(check) != 1:
            raise RuntimeError("Unexpected historical financial_fact_event definition")
        # NEW also covers changes followed by a correction in the same transaction.
        guard = """    IF NEW.cancelled_by_id IS NULL AND NEW.kind<>'unclassified'
        AND public.financial_is_mixed_transfer_debit(NEW.user_id,NEW.source_movement_id) THEN
        RAISE EXCEPTION 'Mixed transfer debit must be unclassified'
            USING ERRCODE='23514', CONSTRAINT='transactions_mixed_transfer_debit_unclassified';
    END IF;
"""
        body = body.replace(check, guard + check, 1)
    body = body.replace(
        " AS $$", " SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$", 1
    )
    op.execute(
        f"CREATE OR REPLACE FUNCTION public.financial_fact_event({arguments}) {body}"
    )


def upgrade() -> None:
    _lock_tables()
    op.execute("""
        CREATE FUNCTION public.financial_is_mixed_transfer_debit(owner_id uuid, movement_id uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT EXISTS (
                SELECT 1 FROM public.import_movements outgoing
                JOIN public.import_movements incoming
                    ON incoming.user_id=outgoing.user_id
                    AND incoming.attempt_id=outgoing.attempt_id
                    AND incoming.row_id=outgoing.row_id
                    AND incoming.side='incoming'
                WHERE outgoing.user_id=owner_id AND outgoing.id=movement_id
                    AND outgoing.side='outgoing' AND outgoing.amount<>-incoming.amount
            )
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION public.financial_is_mixed_transfer_debit(uuid,uuid) "
        "FROM PUBLIC, financeiq_runtime"
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM public.transactions t
                WHERE t.cancelled_by_id IS NULL AND t.kind<>'unclassified'
                    AND public.financial_is_mixed_transfer_debit(t.user_id,t.source_movement_id)
            ) THEN
                RAISE EXCEPTION 'Existing mixed transfer debit must be unclassified'
                    USING ERRCODE='23514', CONSTRAINT='transactions_mixed_transfer_debit_unclassified';
            END IF;
        END $$
    """)
    _replace_fact_event(upgrade=True)


def downgrade() -> None:
    _lock_tables()
    _replace_fact_event(upgrade=False)
    op.execute("DROP FUNCTION public.financial_is_mixed_transfer_debit(uuid,uuid)")
