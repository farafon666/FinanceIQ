"""Validate complete refund, kind and transfer replacement actions."""

from alembic import op

revision: str = "0017"
down_revision: str = "0016"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION public.financial_transition_violations(owner_id uuid, action_id uuid)
        RETURNS TABLE (violation text, transaction_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            WITH selected_action AS (
                SELECT a.id, a.user_id, a.action_type, a.details
                FROM public.financial_actions a WHERE a.user_id=$1 AND a.id=$2
                    AND a.action_type IN ('link_refund','replace_transfer','set_kind')
            ),
            previous_links AS (
                SELECT array_remove(ARRAY[l.outgoing_transaction_id,l.incoming_transaction_id],NULL) AS sides
                FROM selected_action a JOIN public.transfer_links l
                    ON l.user_id=a.user_id AND l.ended_by_action_id=a.id
                WHERE a.action_type='replace_transfer'
            ),
            replacement_links AS (
                SELECT array_remove(ARRAY[l.outgoing_transaction_id,l.incoming_transaction_id],NULL) AS sides
                FROM selected_action a JOIN public.transfer_links l
                    ON l.user_id=a.user_id AND l.confirmation_action_id=a.id
                WHERE a.action_type='replace_transfer'
            ),
            audit AS (
                SELECT i.transaction_id, i.before_state, i.after_state
                FROM selected_action a JOIN public.financial_action_transactions i
                    ON i.user_id=a.user_id AND i.action_id=a.id
            )
            SELECT check_result.violation, i.transaction_id
            FROM selected_action a CROSS JOIN audit i
            CROSS JOIN LATERAL (VALUES
                ('transactions_link_refund_linked',
                    a.action_type='link_refund' AND (
                        i.after_state->>'kind' IS DISTINCT FROM 'refund'
                        OR i.after_state->>'refund_of_transaction_id' IS NULL
                    )),
                ('transactions_set_kind_clear_category',
                    a.action_type='set_kind' AND i.after_state->>'kind'='unclassified'
                    AND i.before_state->>'category_id' IS NOT NULL
                    AND a.details#>'{accepted_plan,parameters,clear_category}' IS DISTINCT FROM 'true'::jsonb),
                ('transactions_set_kind_preserve_category',
                    a.action_type='set_kind' AND i.after_state->>'kind'<>'unclassified'
                    AND (i.before_state->'category_id',i.before_state->'category_origin',
                         i.before_state->'categorization_rule_id') IS DISTINCT FROM
                        (i.after_state->'category_id',i.after_state->'category_origin',
                         i.after_state->'categorization_rule_id'))
            ) AS check_result(violation, invalid)
            WHERE check_result.invalid
            UNION ALL
            SELECT 'transfer_links_replace_pair', NULL::uuid
            FROM selected_action a
            WHERE a.action_type='replace_transfer' AND (
                (SELECT count(*) FROM previous_links)<>1
                OR (SELECT count(*) FROM replacement_links)<>1
                OR NOT EXISTS (
                    SELECT 1 FROM previous_links previous CROSS JOIN replacement_links replacement
                    WHERE cardinality(replacement.sides)=2
                        AND (SELECT count(*) FROM unnest(previous.sides) side(id)
                             WHERE side.id=ANY(replacement.sides))=1
                        AND NOT EXISTS (
                            SELECT 1 FROM unnest(previous.sides) side(id)
                            LEFT JOIN audit i ON i.transaction_id=side.id
                            WHERE NOT (side.id=ANY(replacement.sides))
                                AND i.after_state->>'kind' IS DISTINCT FROM 'unclassified'
                        )
                )
            )
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.financial_check_action_transition() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE checked_action_id uuid; checked_transaction_id uuid; failure text;
        BEGIN
            IF TG_TABLE_NAME='financial_action_transactions' THEN
                checked_action_id:=NEW.action_id;
                checked_transaction_id:=NEW.transaction_id;
            ELSIF TG_OP='INSERT' THEN
                checked_action_id:=NEW.confirmation_action_id;
            ELSIF NEW.ended_by_action_id IS DISTINCT FROM OLD.ended_by_action_id THEN
                checked_action_id:=NEW.ended_by_action_id;
            ELSE
                RETURN NULL;
            END IF;

            SELECT violation INTO failure
            FROM public.financial_transition_violations(NEW.user_id,checked_action_id) v
            WHERE v.transaction_id IS NOT DISTINCT FROM checked_transaction_id
            ORDER BY violation LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION 'Financial action does not match the recorded transition'
                    USING ERRCODE='23514', CONSTRAINT=failure;
            END IF;
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION public.financial_transition_violations(uuid,uuid),
            public.financial_check_action_transition() FROM PUBLIC, financeiq_runtime
    """)
    # Check each new audit item or link event even if the caller runs deferred
    # constraints before it finishes writing the action.
    op.execute("""
        CREATE CONSTRAINT TRIGGER financial_action_transition
        AFTER INSERT ON public.financial_action_transactions DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.before_state<>'{}'::jsonb AND (
            (NEW.before_state->>'kind',NEW.before_state->>'refund_of_transaction_id')
            IS DISTINCT FROM (NEW.after_state->>'kind',NEW.after_state->>'refund_of_transaction_id')
        ))
        EXECUTE FUNCTION public.financial_check_action_transition()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER financial_action_transition
        AFTER INSERT OR UPDATE OF ended_by_action_id ON public.transfer_links
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION public.financial_check_action_transition()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER financial_action_transition ON public.transfer_links")
    op.execute(
        "DROP TRIGGER financial_action_transition ON public.financial_action_transactions"
    )
    op.execute("DROP FUNCTION public.financial_check_action_transition()")
    op.execute("DROP FUNCTION public.financial_transition_violations(uuid,uuid)")
