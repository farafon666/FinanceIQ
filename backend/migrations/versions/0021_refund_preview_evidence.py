"""Check saved refund consent and the available amounts shown in the preview."""

from alembic import op

revision: str = "0021"
down_revision: str = "0020"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        CREATE FUNCTION public.financial_current_refund_available(
            owner_id uuid, original_id uuid, refund_id uuid
        ) RETURNS numeric LANGUAGE sql STABLE STRICT SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT abs(original.amount) - coalesce((
                SELECT sum(abs(refund.amount)) FROM public.transactions refund
                WHERE refund.user_id=$1 AND refund.refund_of_transaction_id=$2
                    AND refund.cancelled_by_id IS NULL AND refund.id<>$3
            ), 0)
            FROM public.transactions original WHERE original.user_id=$1 AND original.id=$2
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.financial_record_refund_preview() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE effects jsonb; target text; checked jsonb;
        BEGIN
            -- The owner lock trigger runs before this trigger. Replace any supplied proof.
            effects := NEW.details#>'{accepted_plan,parameters,effects}';
            target := effects->>'id';
            SELECT jsonb_object_agg(d.part, to_jsonb(public.financial_current_refund_available(
                NEW.user_id,
                CASE WHEN pg_input_is_valid(d.id,'uuid') THEN d.id::uuid END,
                CASE WHEN pg_input_is_valid(target,'uuid') THEN target::uuid END
            )::text)) INTO checked FROM (VALUES
                ('current_original', effects#>>'{current_original,id}'),
                ('proposed_original', effects#>>'{proposed_original,id}')
            ) AS d(part, id);
            NEW.details := jsonb_set(NEW.details, '{result,refund_preview_amounts}',
                checked || jsonb_build_object('recorded_at', extract(epoch FROM NEW.created_at)::text));
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER financial_record_refund_preview
        BEFORE INSERT ON public.financial_actions FOR EACH ROW
        WHEN (NEW.action_type IN ('link_refund','unlink_refund'))
        EXECUTE FUNCTION public.financial_record_refund_preview()
    """)
    op.execute("""
        CREATE FUNCTION public.financial_refund_available_at_action(
            owner_id uuid, original_id uuid, refund_id uuid, accepted_at timestamptz
        ) RETURNS numeric LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
            SELECT abs(original.amount) - coalesce((
                SELECT sum(abs(refund.amount))
                FROM (
                    SELECT DISTINCT i.transaction_id
                    FROM public.financial_action_transactions i
                    WHERE i.user_id=$1 AND i.transaction_id<>$3
                        AND i.after_state->>'refund_of_transaction_id'=$2::text
                ) candidates
                JOIN public.transactions refund
                    ON refund.user_id=$1 AND refund.id=candidates.transaction_id
                CROSS JOIN LATERAL (
                    SELECT i.after_state
                    FROM public.financial_action_transactions i
                    JOIN public.financial_actions a ON a.user_id=i.user_id AND a.id=i.action_id
                    WHERE i.user_id=$1 AND i.transaction_id=refund.id AND a.created_at<$4
                    ORDER BY (i.after_state->>'revision')::bigint DESC
                    LIMIT 1
                ) last_state
                WHERE last_state.after_state->>'refund_of_transaction_id'=$2::text
                    AND last_state.after_state->>'cancelled_by_id' IS NULL
            ), 0)
            FROM public.transactions original WHERE original.user_id=$1 AND original.id=$2
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.financial_check_refund_preview_amount() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE command_type text; effects jsonb; dependent record; available numeric;
        BEGIN
            SELECT a.action_type, a.details#>'{accepted_plan,parameters,effects}'
            INTO command_type,effects FROM public.financial_actions a
            WHERE a.user_id=NEW.user_id AND a.id=NEW.last_action_id
                AND a.action_type IN ('link_refund','unlink_refund');
            -- The complete-plan check diagnoses a mismatched target.
            IF NOT FOUND OR effects->>'id' IS DISTINCT FROM NEW.id::text THEN RETURN NULL; END IF;

            FOR dependent IN SELECT * FROM (VALUES
                (OLD.refund_of_transaction_id, effects->'current_original'),
                (NEW.refund_of_transaction_id, effects->'proposed_original')
            ) AS d(id, planned) WHERE id IS NOT NULL LOOP
                available := public.financial_current_refund_available(NEW.user_id, dependent.id, NEW.id);

                IF dependent.planned->'available_amount' IS DISTINCT FROM to_jsonb(available::text) THEN
                    RAISE EXCEPTION 'Refund limit does not match the recorded preview'
                        USING ERRCODE='23514', CONSTRAINT='transactions_' || command_type || '_preview_amount';
                END IF;
            END LOOP;
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER financial_refund_preview_amount
        AFTER UPDATE ON public.transactions FOR EACH ROW
        WHEN ((OLD.kind,OLD.refund_of_transaction_id) IS DISTINCT FROM
              (NEW.kind,NEW.refund_of_transaction_id))
        EXECUTE FUNCTION public.financial_check_refund_preview_amount()
    """)
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations(uuid,uuid)
        RENAME TO financial_transition_violations_0020
    """)
    op.execute("""
        CREATE FUNCTION public.financial_transition_violations(owner_id uuid, action_id uuid)
        RETURNS TABLE (violation text, transaction_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
            WITH refund_action AS (
                SELECT a.action_type, a.created_at, i.transaction_id, i.before_state, i.after_state,
                       a.details#>'{accepted_plan,parameters}' AS parameters,
                       a.details#>'{result,refund_preview_amounts}' AS checked
                FROM public.financial_actions a
                JOIN public.financial_action_transactions i ON i.user_id=a.user_id AND i.action_id=a.id
                WHERE a.user_id=$1 AND a.id=$2 AND a.action_type IN ('link_refund','unlink_refund')
            )
            SELECT * FROM public.financial_transition_violations_0020($1,$2)
            UNION
            SELECT 'transactions_link_refund_clear_category', r.transaction_id
            FROM refund_action r
            WHERE r.action_type='link_refund' AND r.before_state->>'category_id' IS NOT NULL
                AND (r.parameters#>'{request,consents}' @> '["clear_category"]') IS NOT TRUE
            UNION
            SELECT 'transactions_' || r.action_type || '_preview_amount', r.transaction_id
            FROM refund_action r
            CROSS JOIN LATERAL (VALUES
                ('current_original', r.before_state->>'refund_of_transaction_id'),
                ('proposed_original', r.after_state->>'refund_of_transaction_id')
            ) AS d(part, original_id)
            WHERE d.original_id IS NOT NULL
                AND r.parameters#>>'{effects,id}'=r.transaction_id::text
                AND r.parameters#>ARRAY['effects',d.part,'available_amount'] IS DISTINCT FROM
                CASE WHEN r.checked->>'recorded_at'=extract(epoch FROM r.created_at)::text
                    THEN r.checked->d.part
                    ELSE to_jsonb(public.financial_refund_available_at_action(
                        $1, d.original_id::uuid, r.transaction_id, r.created_at
                    )::text)
                END
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION public.financial_transition_violations(uuid,uuid),
            public.financial_current_refund_available(uuid,uuid,uuid),
            public.financial_record_refund_preview(),
            public.financial_check_refund_preview_amount(),
            public.financial_refund_available_at_action(uuid,uuid,uuid,timestamptz)
        FROM PUBLIC, financeiq_runtime
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("DROP TRIGGER financial_refund_preview_amount ON public.transactions")
    op.execute(
        "DROP TRIGGER financial_record_refund_preview ON public.financial_actions"
    )
    op.execute("DROP FUNCTION public.financial_check_refund_preview_amount()")
    op.execute("DROP FUNCTION public.financial_record_refund_preview()")
    op.execute("DROP FUNCTION public.financial_transition_violations(uuid,uuid)")
    op.execute(
        "DROP FUNCTION public.financial_refund_available_at_action(uuid,uuid,uuid,timestamptz)"
    )
    op.execute(
        "DROP FUNCTION public.financial_current_refund_available(uuid,uuid,uuid)"
    )
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations_0020(uuid,uuid)
        RENAME TO financial_transition_violations
    """)
