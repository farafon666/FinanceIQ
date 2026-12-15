"""Enforce refund unlink and archived category assignment in PostgreSQL."""

from pathlib import Path
from runpy import run_path
from typing import cast

from alembic import op

revision: str = "0015"
down_revision: str = "0014"
branch_labels: str | None = None
depends_on: str | None = None

_UNLINK_CHECK = (
    "        IF a.action_type='unlink_transfer' AND NEW.kind<>'unclassified' THEN"
)
_ARCHIVE_CHECK = (
    "    IF NEW.category_id IS NOT NULL AND "
    "(TG_OP='INSERT' OR NEW.category_id IS DISTINCT FROM OLD.category_id)"
)


def _replace_prepare_fact(*, enforce: bool) -> None:
    # 0007 still defines this function at 0014. Reuse its exact downgrade body.
    previous = run_path(str(Path(__file__).with_name("0007_financial_constraints.py")))
    functions = cast("dict[str, tuple[str, str]]", previous["FUNCTIONS"])
    arguments, body = functions["financial_prepare_fact"]
    if enforce:
        if body.count(_UNLINK_CHECK) != 1 or body.count(_ARCHIVE_CHECK) != 1:
            raise RuntimeError(
                "Unexpected historical financial_prepare_fact definition"
            )
        body = body.replace(
            _UNLINK_CHECK,
            """        IF a.action_type='unlink_refund' AND NEW.kind<>'unclassified' THEN
            RAISE EXCEPTION 'Unlinking a refund requires unclassified state'
                USING ERRCODE='23514', CONSTRAINT='transactions_unlink_refund_unclassified';
        END IF;
"""
            + _UNLINK_CHECK,
            1,
        )
        body = body.replace(
            _ARCHIVE_CHECK,
            """    IF NEW.category_id IS NOT NULL AND (
        TG_OP='INSERT' OR (NEW.category_id,NEW.category_origin,NEW.categorization_rule_id)
            IS DISTINCT FROM (OLD.category_id,OLD.category_origin,OLD.categorization_rule_id)
    )""",
            1,
        )
    body = body.replace(
        " AS $$", " SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$", 1
    )
    op.execute(
        f"CREATE OR REPLACE FUNCTION public.financial_prepare_fact({arguments}) {body}"
    )


def upgrade() -> None:
    # Keep fact updates out until both the audit check and the replacement commit.
    op.execute("LOCK TABLE public.transactions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM public.transactions fact
                CROSS JOIN LATERAL (
                    SELECT action.action_type, audit.before_state->>'kind' AS before_kind
                    FROM public.financial_action_transactions audit
                    JOIN public.financial_actions action
                        ON action.user_id=audit.user_id AND action.id=audit.action_id
                    WHERE audit.user_id=fact.user_id AND audit.transaction_id=fact.id
                        AND (audit.before_state->>'kind')
                            IS DISTINCT FROM (audit.after_state->>'kind')
                    ORDER BY (audit.after_state->>'revision')::bigint DESC
                    LIMIT 1
                ) latest_kind_change
                WHERE fact.cancelled_by_id IS NULL AND fact.kind IN ('income','expense')
                    AND latest_kind_change.action_type='unlink_refund'
                    AND latest_kind_change.before_kind='refund'
            ) THEN
                RAISE EXCEPTION 'Active transaction retains an invalid refund unlink classification'
                    USING ERRCODE='23514', CONSTRAINT='transactions_unlink_refund_unclassified';
            END IF;
        END
        $$
    """)
    _replace_prepare_fact(enforce=True)


def downgrade() -> None:
    op.execute("LOCK TABLE public.transactions IN SHARE ROW EXCLUSIVE MODE")
    _replace_prepare_fact(enforce=False)
