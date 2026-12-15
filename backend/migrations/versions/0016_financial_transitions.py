"""Enforce manual categories, transfer replacements and unlinked refund transitions."""

from alembic import op

revision: str = "0016"
down_revision: str = "0015"
branch_labels: str | None = None
depends_on: str | None = None

_ACTIVE_CONFLICTS = """
    SELECT fact.id AS transaction_id, action.id AS action_id,
           'transactions_set_category_manual_origin' AS violation
    FROM public.transactions fact
    CROSS JOIN LATERAL (
        SELECT audit.action_id
        FROM public.financial_action_transactions audit
        WHERE audit.user_id=fact.user_id AND audit.transaction_id=fact.id
            AND (audit.before_state->'category_id', audit.before_state->'category_origin',
                 audit.before_state->'categorization_rule_id') IS DISTINCT FROM
                (audit.after_state->'category_id', audit.after_state->'category_origin',
                 audit.after_state->'categorization_rule_id')
        ORDER BY (audit.after_state->>'revision')::bigint DESC
        LIMIT 1
    ) latest
    JOIN public.financial_actions action
        ON action.user_id=fact.user_id AND action.id=latest.action_id
    WHERE fact.cancelled_by_id IS NULL AND fact.category_origin<>'manual'
        AND action.action_type='set_category'
    UNION ALL
    SELECT fact.id, action.id, 'transactions_replace_transfer_unclassified'
    FROM public.transactions fact
    CROSS JOIN LATERAL (
        SELECT audit.action_id, audit.before_state->>'kind' AS before_kind
        FROM public.financial_action_transactions audit
        WHERE audit.user_id=fact.user_id AND audit.transaction_id=fact.id
            AND (audit.before_state->>'kind') IS DISTINCT FROM (audit.after_state->>'kind')
        ORDER BY (audit.after_state->>'revision')::bigint DESC
        LIMIT 1
    ) latest
    JOIN public.financial_actions action
        ON action.user_id=fact.user_id AND action.id=latest.action_id
    WHERE fact.cancelled_by_id IS NULL AND fact.kind NOT IN ('transfer','unclassified')
        AND action.action_type='replace_transfer' AND latest.before_kind='transfer'
    UNION ALL
    SELECT fact.id, action.id, 'transactions_confirm_unlinked_refund_from_unclassified'
    FROM public.transactions fact
    JOIN public.financial_actions action
        ON action.user_id=fact.user_id AND action.id=fact.refund_action_id
    JOIN public.financial_action_transactions audit
        ON audit.user_id=fact.user_id AND audit.action_id=action.id
        AND audit.transaction_id=fact.id
    WHERE fact.cancelled_by_id IS NULL AND fact.kind='refund'
        AND fact.refund_of_transaction_id IS NULL
        AND action.action_type='confirm_unlinked_refund'
        AND (audit.before_state->>'kind') IS DISTINCT FROM 'unclassified'
"""


def upgrade() -> None:
    op.execute("LOCK TABLE public.transactions IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        DECLARE conflict_name text;
        BEGIN
            SELECT violation INTO conflict_name FROM ({_ACTIVE_CONFLICTS}) conflicts LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION 'Active transaction retains an invalid financial transition'
                    USING ERRCODE='23514', CONSTRAINT=conflict_name;
            END IF;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.financial_check_transaction_transition() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE action_kind text;
        BEGIN
            -- financial_prepare_fact has already verified that this action is fresh.
            SELECT action_type INTO action_kind FROM public.financial_actions
                WHERE user_id=NEW.user_id AND id=NEW.last_action_id;

            IF action_kind='set_category' AND NEW.category_origin<>'manual' THEN
                RAISE EXCEPTION 'Category changes require manual origin'
                    USING ERRCODE='23514', CONSTRAINT='transactions_set_category_manual_origin';
            ELSIF action_kind='replace_transfer' AND OLD.kind='transfer'
                AND NEW.kind NOT IN ('transfer','unclassified') THEN
                RAISE EXCEPTION 'A removed transfer side must become unclassified'
                    USING ERRCODE='23514', CONSTRAINT='transactions_replace_transfer_unclassified';
            ELSIF action_kind='confirm_unlinked_refund' AND OLD.kind<>'unclassified' THEN
                RAISE EXCEPTION 'An unlinked refund must start from unclassified state'
                    USING ERRCODE='23514',
                    CONSTRAINT='transactions_confirm_unlinked_refund_from_unclassified';
            END IF;
            RETURN NULL;
        END
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION public.financial_check_transaction_transition() "
        "FROM PUBLIC, financeiq_runtime"
    )
    op.execute("""
        CREATE TRIGGER financial_transaction_transition
        AFTER UPDATE ON public.transactions
        FOR EACH ROW WHEN (
            NEW.cancelled_by_id IS NULL AND NEW.last_action_id IS DISTINCT FROM OLD.last_action_id
            AND (
                (NEW.category_origin<>'manual' AND OLD.kind=NEW.kind
                    AND (NEW.category_id,NEW.category_origin,NEW.categorization_rule_id)
                        IS DISTINCT FROM (OLD.category_id,OLD.category_origin,OLD.categorization_rule_id))
                OR (OLD.kind='transfer' AND NEW.kind NOT IN ('transfer','unclassified'))
                OR (OLD.kind<>'unclassified' AND NEW.kind='refund' AND NEW.refund_of_transaction_id IS NULL
                    AND (NEW.kind,NEW.refund_of_transaction_id)
                        IS DISTINCT FROM (OLD.kind,OLD.refund_of_transaction_id))
            )
        )
        EXECUTE FUNCTION public.financial_check_transaction_transition()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER financial_transaction_transition ON public.transactions")
    op.execute("DROP FUNCTION public.financial_check_transaction_transition()")
