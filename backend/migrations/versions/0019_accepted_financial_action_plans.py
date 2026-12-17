"""Match manual category, refund and transfer unlink results to their plans."""

from alembic import op

revision: str = "0019"
down_revision: str = "0018"
branch_labels: str | None = None
depends_on: str | None = None


def _replace_audit_trigger(*, check_category: bool) -> None:
    category_change = (
        """
        OR (NEW.before_state->'category_id', NEW.before_state->'category_origin',
            NEW.before_state->'categorization_rule_id') IS DISTINCT FROM
           (NEW.after_state->'category_id', NEW.after_state->'category_origin',
            NEW.after_state->'categorization_rule_id')
    """
        if check_category
        else ""
    )
    op.execute(
        "DROP TRIGGER financial_action_transition ON public.financial_action_transactions"
    )
    op.execute(f"""
        CREATE CONSTRAINT TRIGGER financial_action_transition
        AFTER INSERT ON public.financial_action_transactions DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.before_state<>'{{}}'::jsonb AND (
            (NEW.before_state->>'kind',NEW.before_state->>'refund_of_transaction_id')
            IS DISTINCT FROM (NEW.after_state->>'kind',NEW.after_state->>'refund_of_transaction_id')
            {category_change}
        ))
        EXECUTE FUNCTION public.financial_check_action_transition()
    """)


def upgrade() -> None:
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations(uuid,uuid)
        RENAME TO financial_transition_violations_0018
    """)
    op.execute("""
        CREATE FUNCTION public.financial_transition_violations(owner_id uuid, action_id uuid)
        RETURNS TABLE (violation text, transaction_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            WITH selected_action AS (
                SELECT a.id, a.user_id, a.action_type,
                       a.details#>'{accepted_plan,parameters}' AS parameters
                FROM public.financial_actions a WHERE a.user_id=$1 AND a.id=$2
                    AND a.action_type IN ('set_category','link_refund','unlink_transfer')
            )
            SELECT v.violation, v.transaction_id
            FROM public.financial_transition_violations_0018($1,$2) v
            UNION ALL
            SELECT check_result.violation, i.transaction_id
            FROM selected_action a JOIN public.financial_action_transactions i
                ON i.user_id=a.user_id AND i.action_id=a.id
            CROSS JOIN LATERAL (VALUES
                ('transactions_set_category_plan', a.action_type='set_category' AND (
                    a.parameters->'transaction_id' IS DISTINCT FROM to_jsonb(i.transaction_id)
                    OR a.parameters->'category_id' IS DISTINCT FROM i.after_state->'category_id'
                )),
                ('transactions_link_refund_plan', a.action_type='link_refund'
                    AND i.after_state->>'kind'='refund'
                    AND i.after_state->>'refund_of_transaction_id' IS NOT NULL AND (
                        a.parameters#>'{request,transaction_id}' IS DISTINCT FROM to_jsonb(i.transaction_id)
                        OR a.parameters#>'{effects,id}' IS DISTINCT FROM to_jsonb(i.transaction_id)
                        OR a.parameters#>'{request,choice,original_transaction_id}'
                            IS DISTINCT FROM i.after_state->'refund_of_transaction_id'
                        OR a.parameters#>'{effects,after,refund_of_transaction_id}'
                            IS DISTINCT FROM i.after_state->'refund_of_transaction_id'
                    )),
                ('transfer_links_unlink_plan', a.action_type='unlink_transfer' AND NOT EXISTS (
                    SELECT 1 FROM public.transfer_links l
                    WHERE l.user_id=a.user_id AND l.ended_by_action_id=a.id
                        AND i.transaction_id IN (l.outgoing_transaction_id,l.incoming_transaction_id)
                ))
            ) AS check_result(violation, invalid)
            WHERE check_result.invalid
            UNION ALL
            SELECT 'transfer_links_unlink_plan', NULL::uuid
            FROM selected_action a
            WHERE a.action_type='unlink_transfer' AND (
                a.parameters->'transfer_links' IS DISTINCT FROM '[]'::jsonb
                OR (SELECT jsonb_agg(l.id) FROM public.transfer_links l
                    WHERE l.user_id=a.user_id AND l.ended_by_action_id=a.id)
                    IS DISTINCT FROM jsonb_build_array(a.parameters->'ended_transfer_link_id')
            )
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION public.financial_transition_violations(uuid,uuid)
        FROM PUBLIC, financeiq_runtime
    """)
    _replace_audit_trigger(check_category=True)


def downgrade() -> None:
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    _replace_audit_trigger(check_category=False)
    op.execute("DROP FUNCTION public.financial_transition_violations(uuid,uuid)")
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations_0018(uuid,uuid)
        RENAME TO financial_transition_violations
    """)
