"""Require category removal consent and one link per transfer confirmation."""

from alembic import op

revision: str = "0018"
down_revision: str = "0017"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # Each checked transition must insert its action in the same transaction.
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations(uuid,uuid)
        RENAME TO financial_transition_violations_0017
    """)
    op.execute("""
        CREATE FUNCTION public.financial_transition_violations(owner_id uuid, action_id uuid)
        RETURNS TABLE (violation text, transaction_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            WITH selected_action AS (
                SELECT a.id, a.user_id, a.action_type, a.details,
                    a.details#>'{accepted_plan,consents}' AS consents,
                    a.details#>'{accepted_plan,parameters,transfer_links}' AS planned_links
                FROM public.financial_actions a
                WHERE a.user_id=$1 AND a.id=$2
                    AND a.action_type IN ('confirm_transfer','replace_transfer','link_refund')
            )
            SELECT v.violation, v.transaction_id
            FROM public.financial_transition_violations_0017($1,$2) v
            UNION ALL
            SELECT CASE WHEN a.action_type='link_refund'
                THEN 'transactions_link_refund_clear_category'
                ELSE 'transactions_transfer_clear_categories'
            END, i.transaction_id
            FROM selected_action a JOIN public.financial_action_transactions i
                ON i.user_id=a.user_id AND i.action_id=a.id
            WHERE i.before_state->>'category_id' IS NOT NULL
                AND i.after_state->>'category_id' IS NULL
                AND CASE a.action_type
                    WHEN 'confirm_transfer' THEN
                        a.details#>'{accepted_plan,parameters,request,clear_categories}'
                            IS DISTINCT FROM 'true'::jsonb
                    WHEN 'replace_transfer' THEN (a.consents @> '["clear_categories"]') IS NOT TRUE
                    WHEN 'link_refund' THEN (a.consents @> '["clear_category"]') IS NOT TRUE
                END
            UNION ALL
            SELECT 'transfer_links_confirm_single', NULL::uuid
            FROM selected_action a
            WHERE a.action_type='confirm_transfer' AND (
                CASE WHEN jsonb_typeof(a.planned_links)='array'
                    THEN jsonb_array_length(a.planned_links)
                END IS DISTINCT FROM 1
                OR (SELECT count(*) FROM public.transfer_links l
                    WHERE l.user_id=a.user_id AND l.confirmation_action_id=a.id)<>1
            )
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION public.financial_transition_violations(uuid,uuid)
        FROM PUBLIC, financeiq_runtime
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("DROP FUNCTION public.financial_transition_violations(uuid,uuid)")
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations_0017(uuid,uuid)
        RENAME TO financial_transition_violations
    """)
