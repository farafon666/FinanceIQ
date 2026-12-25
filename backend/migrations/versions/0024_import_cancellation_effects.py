"""Apply cancellation effects and compare complete books in sets."""

from pathlib import Path
from runpy import run_path
from typing import cast

from alembic import op

revision: str = "0024"
down_revision: str = "0023"
branch_labels = None
depends_on = None


def _install(*, upgraded: bool) -> None:
    original = run_path(str(Path(__file__).with_name("0007_financial_constraints.py")))
    functions = cast(dict[str, tuple[str, str]], original["FUNCTIONS"])
    arguments, check = functions["financial_check_cancellation"]
    if upgraded:
        check = check.replace(
            "public.financial_same_set(",
            "public.financial_import_same_set(a.details#>'{accepted_plan,parameters,reviewed_preview}' IS NOT NULL,",
        )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION public.financial_check_cancellation({arguments})
        {check.replace(" AS $$", " SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$", 1)}
    """)
    op.execute("DROP TRIGGER financial_fact_effects ON public.transactions")
    if not upgraded:
        _, body = functions["financial_fact_effects"]
        op.execute(f"""
            CREATE OR REPLACE FUNCTION public.financial_fact_effects()
            {body.replace(" AS $$", " SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$", 1)}
        """)
        op.execute("""
            CREATE TRIGGER financial_fact_effects AFTER UPDATE ON public.transactions
            FOR EACH ROW EXECUTE FUNCTION public.financial_fact_effects()
        """)
        return

    op.execute("""
        CREATE OR REPLACE FUNCTION public.financial_fact_effects() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM updated_facts fact JOIN previous_facts previous USING (user_id,id)
                WHERE previous.cancelled_by_id IS NULL AND fact.cancelled_by_id IS NOT NULL
            ) THEN RETURN NULL; END IF;

            IF EXISTS (
                SELECT 1 FROM updated_facts fact JOIN previous_facts previous USING (user_id,id)
                LEFT JOIN public.import_cancellations cancellation
                    ON cancellation.user_id=fact.user_id AND cancellation.id=fact.cancelled_by_id
                WHERE previous.cancelled_by_id IS NULL AND fact.cancelled_by_id IS NOT NULL
                    AND (cancellation.action_id IS NULL OR cancellation.action_id IS DISTINCT FROM fact.last_action_id)
            ) THEN RAISE EXCEPTION 'Fact change requires its originating action' USING ERRCODE='23514'; END IF;

            UPDATE public.accounts account SET facts_version=account.facts_version+excluded.fact_count
            FROM (
                SELECT fact.user_id,fact.account_id,count(*) AS fact_count
                FROM updated_facts fact JOIN previous_facts previous USING (user_id,id)
                WHERE previous.cancelled_by_id IS NULL AND fact.cancelled_by_id IS NOT NULL
                GROUP BY fact.user_id,fact.account_id
            ) excluded
            WHERE account.user_id=excluded.user_id AND account.id=excluded.account_id;

            UPDATE public.history_confirmations confirmation SET revocation_action_id=affected.action_id
            FROM (
                SELECT DISTINCT ON (h.user_id,h.id) h.user_id,h.id,fact.last_action_id AS action_id
                FROM updated_facts fact JOIN previous_facts previous USING (user_id,id)
                JOIN public.history_confirmations h ON h.user_id=fact.user_id AND h.account_id=fact.account_id
                    AND h.revocation_action_id IS NULL AND fact.occurred_on BETWEEN h.start_date AND h.end_date
                JOIN public.financial_actions action ON action.user_id=fact.user_id AND action.id=fact.last_action_id
                WHERE previous.cancelled_by_id IS NULL AND fact.cancelled_by_id IS NOT NULL
                ORDER BY h.user_id,h.id,action.created_at,action.id
            ) affected
            WHERE confirmation.user_id=affected.user_id AND confirmation.id=affected.id
                AND confirmation.revocation_action_id IS NULL;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER financial_fact_effects AFTER UPDATE ON public.transactions
        REFERENCING OLD TABLE AS previous_facts NEW TABLE AS updated_facts
        FOR EACH STATEMENT EXECUTE FUNCTION public.financial_fact_effects()
    """)


def upgrade() -> None:
    _install(upgraded=True)


def downgrade() -> None:
    _install(upgraded=False)
