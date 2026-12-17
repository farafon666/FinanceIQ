"""Bind transaction actions to the accepted request and the complete audit."""

from alembic import op

revision: str = "0020"
down_revision: str = "0019"
branch_labels: str | None = None
depends_on: str | None = None

_ACTIONS = """'set_category','set_kind','confirm_transfer','replace_transfer','unlink_transfer',
              'link_refund','unlink_refund','confirm_unlinked_refund'"""

_CHECK_PLAN = f"""
CREATE FUNCTION public.transaction_plan_violation(owner_id uuid, action_id uuid)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    command_type text; parameters jsonb; request jsonb; effects jsonb; audit jsonb;
    target text; counterpart text; before_state jsonb; after_state jsonb;
    affected jsonb; expected_ids jsonb; next_kind text;
    created_links jsonb; ended_links jsonb; new_link jsonb; old_link jsonb;
    new_sides text[]; old_sides text[];
    original text; original_state jsonb; refund_result jsonb;
    violation text;
BEGIN
    SELECT a.action_type, a.details#>'{{accepted_plan,parameters}}'
    INTO command_type, parameters
    FROM public.financial_actions a WHERE a.user_id=$1 AND a.id=$2
        AND a.action_type IN ({_ACTIONS});
    IF NOT FOUND THEN RETURN NULL; END IF;

    SELECT coalesce(jsonb_object_agg(i.transaction_id,
        jsonb_build_object('before', i.before_state, 'after', i.after_state)), '{{}}')
    INTO audit FROM public.financial_action_transactions i
    WHERE i.user_id=$1 AND i.action_id=$2;

    request := parameters->'request';
    effects := parameters->'effects';
    target := CASE WHEN command_type IN ('set_category','set_kind') THEN parameters->>'transaction_id'
                   ELSE request->>'transaction_id' END;
    before_state := audit#>ARRAY[target,'before'];
    after_state := audit#>ARRAY[target,'after'];

    IF command_type IN ('confirm_transfer','replace_transfer','unlink_transfer') THEN
        SELECT coalesce(jsonb_agg(link) FILTER (WHERE confirmation_action_id=$2), '[]'),
               coalesce(jsonb_agg(link) FILTER (WHERE ended_by_action_id=$2), '[]')
        INTO created_links, ended_links
        FROM (
            SELECT l.confirmation_action_id, l.ended_by_action_id,
                   jsonb_build_object('id',l.id,'outgoing_transaction_id',l.outgoing_transaction_id,
                                      'incoming_transaction_id',l.incoming_transaction_id) AS link
            FROM public.transfer_links l WHERE l.user_id=$1
                AND (l.confirmation_action_id=$2 OR l.ended_by_action_id=$2)
        ) links;
        violation := 'transfer_links_' || split_part(command_type,'_',1) || '_plan';
        IF parameters->'transfer_links' IS DISTINCT FROM created_links
            OR jsonb_array_length(created_links) <> (CASE WHEN command_type='unlink_transfer' THEN 0 ELSE 1 END)
            OR jsonb_array_length(ended_links) <> (CASE WHEN command_type='confirm_transfer' THEN 0 ELSE 1 END)
            OR before_state IS NULL THEN
            RETURN violation;
        END IF;

        new_link := created_links->0;
        old_link := ended_links->0;
        new_sides := array_remove(ARRAY[new_link->>'outgoing_transaction_id',
                                        new_link->>'incoming_transaction_id'], NULL);
        old_sides := array_remove(ARRAY[old_link->>'outgoing_transaction_id',
                                        old_link->>'incoming_transaction_id'], NULL);
        SELECT coalesce(jsonb_agg(DISTINCT side), '[]') INTO expected_ids
        FROM unnest(new_sides || old_sides) AS ids(side);
        IF NOT public.financial_same_set(expected_ids,
                (SELECT coalesce(jsonb_agg(id), '[]') FROM jsonb_object_keys(audit) ids(id)))
            OR EXISTS (
                SELECT 1 FROM jsonb_each(audit) AS i(id, state)
                WHERE state#>>'{{after,kind}}' IS DISTINCT FROM
                    CASE WHEN id=ANY(new_sides) THEN 'transfer' ELSE 'unclassified' END
            ) THEN
            RETURN violation;
        END IF;

        IF command_type='confirm_transfer' THEN
            counterpart := request#>>'{{counterpart,transaction_id}}';
            IF NOT target=ANY(new_sides)
                OR request->'expected_revision' IS DISTINCT FROM before_state->'revision'
                OR before_state->>'kind' IN ('transfer','refund')
                OR (CASE WHEN cardinality(new_sides)=1 THEN
                    request->'counterpart' IS DISTINCT FROM 'null'::jsonb
                ELSE counterpart IS NULL OR counterpart=target OR NOT counterpart=ANY(new_sides)
                    OR request#>'{{counterpart,expected_revision}}'
                        IS DISTINCT FROM audit#>ARRAY[counterpart,'before','revision']
                    OR audit#>>ARRAY[counterpart,'before','kind'] IN ('transfer','refund')
                END) THEN
                RETURN violation;
            END IF;
            RETURN NULL;
        END IF;

        counterpart := request->>'counterpart_transaction_id';
        IF NOT target=ANY(old_sides)
            OR parameters->'ended_transfer_link_id' IS DISTINCT FROM old_link->'id'
            OR effects->'ended_link' IS DISTINCT FROM old_link
            OR effects->'proposed_outgoing_id'
                IS DISTINCT FROM coalesce(new_link->'outgoing_transaction_id','null'::jsonb)
            OR effects->'proposed_incoming_id'
                IS DISTINCT FROM coalesce(new_link->'incoming_transaction_id','null'::jsonb)
            OR (CASE WHEN command_type='unlink_transfer' THEN
                request->'counterpart_transaction_id' IS DISTINCT FROM 'null'::jsonb
            ELSE counterpart IS NULL OR counterpart=target OR counterpart=ANY(old_sides)
                OR cardinality(new_sides)<>2 OR NOT target=ANY(new_sides)
                OR NOT counterpart=ANY(new_sides)
                OR request->'own_accounts' IS DISTINCT FROM 'true'::jsonb
                OR (audit#>>ARRAY[counterpart,'before','category_id'] IS NOT NULL
                    AND request->'clear_categories' IS DISTINCT FROM 'true'::jsonb)
            END) THEN
            RETURN violation;
        END IF;
        SELECT jsonb_agg(jsonb_build_object(
            'id',i.id,'revision',i.state#>'{{before,revision}}','account_id',t.account_id,
            'occurred_on',t.occurred_on,'amount',t.amount::text,
            'before_kind',i.state#>'{{before,kind}}','after_kind',i.state#>'{{after,kind}}',
            'before_category_id',i.state#>'{{before,category_id}}',
            'after_category_id',i.state#>'{{after,category_id}}') ORDER BY t.id)
        INTO affected FROM jsonb_each(audit) AS i(id, state)
        JOIN public.transactions t ON t.user_id=$1 AND t.id=i.id::uuid;
        IF NOT public.financial_same_set(effects->'affected',affected) THEN
            RETURN violation;
        END IF;
        RETURN NULL;
    END IF;

    violation := 'transactions_' || command_type || '_plan';
    IF before_state IS NULL OR (audit-target)<>'{{}}'::jsonb THEN RETURN violation; END IF;

    IF command_type IN ('set_category','set_kind') THEN
        IF parameters->'expected_revision' IS DISTINCT FROM before_state->'revision' THEN
            RETURN violation;
        END IF;
        IF command_type='set_category' THEN
            IF parameters->'category_id' IS DISTINCT FROM after_state->'category_id'
                OR after_state->>'category_origin' IS DISTINCT FROM 'manual'
                OR before_state->'kind' IS DISTINCT FROM after_state->'kind' THEN
                RETURN violation;
            END IF;
        ELSE
            next_kind := parameters->>'kind';
            IF next_kind IS NULL OR next_kind NOT IN ('income','expense','unclassified')
                OR before_state->>'kind' IN ('transfer','refund')
                OR next_kind IS DISTINCT FROM after_state->>'kind'
                OR (next_kind='unclassified' AND before_state->>'category_id' IS NOT NULL
                    AND parameters->'clear_category' IS DISTINCT FROM 'true'::jsonb) THEN
                RETURN violation;
            END IF;
        END IF;
        RETURN NULL;
    END IF;

    IF effects->>'id' IS DISTINCT FROM target
        OR effects->'revision' IS DISTINCT FROM before_state->'revision'
        OR effects#>'{{before,kind}}' IS DISTINCT FROM before_state->'kind'
        OR effects#>'{{before,refund_of_transaction_id}}' IS DISTINCT FROM before_state->'refund_of_transaction_id'
        OR request#>>'{{choice,operation}}' IS DISTINCT FROM (CASE command_type
            WHEN 'link_refund' THEN 'link' WHEN 'unlink_refund' THEN 'unlink' ELSE 'confirm_unlinked'
        END) THEN
        RETURN violation;
    END IF;
    refund_result := jsonb_build_object(
        'kind',after_state->'kind','refund_of_transaction_id',after_state->'refund_of_transaction_id',
        'category_id',after_state->'category_id','category_origin',after_state->'category_origin',
        'categorization_rule_id',after_state->'categorization_rule_id','refund_warning',NULL);

    IF command_type='link_refund' THEN
        original := request#>>'{{choice,original_transaction_id}}';
        IF after_state->>'kind' IS DISTINCT FROM 'refund'
            OR original IS NULL OR original IS DISTINCT FROM after_state->>'refund_of_transaction_id'
            OR original IS DISTINCT FROM effects#>>'{{proposed_original,id}}' THEN
            RETURN violation;
        END IF;
        SELECT i.after_state INTO original_state
        FROM public.financial_action_transactions i
        WHERE i.user_id=$1 AND i.transaction_id=original::uuid
            AND i.after_state->'revision'=effects#>'{{proposed_original,revision}}';
        IF original_state IS NULL OR original_state->>'cancelled_by_id' IS NOT NULL
            OR original_state->>'kind' NOT IN ('income','expense') THEN
            RETURN violation;
        END IF;
        refund_result := refund_result || jsonb_build_object(
            'category_id',original_state->'category_id','category_origin','inherited');
    ELSIF command_type='unlink_refund' THEN
        IF before_state->>'kind' IS DISTINCT FROM 'refund'
            OR after_state->>'kind' IS DISTINCT FROM 'unclassified'
            OR after_state->>'refund_of_transaction_id' IS NOT NULL
            OR after_state->>'refund_action_id' IS NOT NULL THEN
            RETURN violation;
        END IF;
    ELSE
        IF before_state->>'kind' IS DISTINCT FROM 'unclassified'
            OR after_state->>'kind' IS DISTINCT FROM 'refund'
            OR after_state->>'refund_of_transaction_id' IS NOT NULL
            OR after_state->>'category_origin' IS DISTINCT FROM 'manual'
            OR request#>'{{choice,category_id}}' IS DISTINCT FROM after_state->'category_id' THEN
            RETURN violation;
        END IF;
        refund_result := refund_result || '{{"refund_warning":"unverified_limit"}}'::jsonb;
    END IF;
    IF effects->'after' IS DISTINCT FROM refund_result THEN RETURN violation; END IF;
    RETURN NULL;
END
$$
"""

_CHECK_ORIGINAL_REVISION = """
CREATE FUNCTION public.check_transaction_refund_original_revision() RETURNS trigger
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE command_type text; effects jsonb; dependent record; actual_revision jsonb;
BEGIN
    SELECT a.action_type,a.details#>'{accepted_plan,parameters,effects}'
    INTO command_type,effects FROM public.financial_actions a
    WHERE a.user_id=NEW.user_id AND a.id=NEW.last_action_id
        AND a.action_type IN ('link_refund','unlink_refund');
    IF NOT FOUND THEN RETURN NULL; END IF;
    FOR dependent IN SELECT * FROM (VALUES
        (OLD.refund_of_transaction_id, effects->'current_original'),
        (NEW.refund_of_transaction_id, effects->'proposed_original')
    ) AS d(id, planned) WHERE id IS NOT NULL LOOP
        SELECT to_jsonb(t.revision) INTO actual_revision FROM public.transactions t
        WHERE t.user_id=NEW.user_id AND t.id=dependent.id AND t.cancelled_by_id IS NULL;
        IF actual_revision IS NULL OR dependent.planned->'id' IS DISTINCT FROM to_jsonb(dependent.id)
            OR dependent.planned->'revision' IS DISTINCT FROM actual_revision THEN
            RAISE EXCEPTION 'Refund original does not match the recorded revision'
                USING ERRCODE='23514', CONSTRAINT='transactions_' || command_type || '_plan';
        END IF;
    END LOOP;
    RETURN NULL;
END
$$
"""


def _replace_transition_triggers(*, complete_plan: bool) -> None:
    for table in ("financial_action_transactions", "transfer_links"):
        op.execute(f"DROP TRIGGER financial_action_transition ON public.{table}")
    trigger_function = (
        "check_transaction_accepted_plan"
        if complete_plan
        else "financial_check_action_transition"
    )
    audit_filter = (
        "NEW.after_state->'cancelled_by_id'='null'::jsonb"
        if complete_plan
        else """
        ((NEW.before_state->>'kind',NEW.before_state->>'refund_of_transaction_id')
          IS DISTINCT FROM (NEW.after_state->>'kind',NEW.after_state->>'refund_of_transaction_id')
         OR (NEW.before_state->'category_id',NEW.before_state->'category_origin',
             NEW.before_state->'categorization_rule_id') IS DISTINCT FROM
            (NEW.after_state->'category_id',NEW.after_state->'category_origin',
             NEW.after_state->'categorization_rule_id'))"""
    )
    op.execute(f"""
        CREATE CONSTRAINT TRIGGER financial_action_transition
        AFTER INSERT ON public.financial_action_transactions DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.before_state<>'{{}}'::jsonb AND {audit_filter})
        EXECUTE FUNCTION public.{trigger_function}()
    """)
    op.execute(f"""
        CREATE CONSTRAINT TRIGGER financial_action_transition
        AFTER INSERT OR UPDATE OF ended_by_action_id ON public.transfer_links
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION public.{trigger_function}()
    """)


def upgrade() -> None:
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations(uuid,uuid)
        RENAME TO financial_transition_violations_0019
    """)
    op.execute(_CHECK_PLAN)
    op.execute(_CHECK_ORIGINAL_REVISION)
    op.execute("""
        CREATE FUNCTION public.financial_transition_violations(owner_id uuid, action_id uuid)
        RETURNS TABLE (violation text, transaction_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
            SELECT * FROM public.financial_transition_violations_0019($1,$2)
            UNION
            SELECT v.violation, NULL::uuid
            FROM public.transaction_plan_violation($1,$2) AS v(violation)
            WHERE v.violation IS NOT NULL
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.has_transaction_action_conflict(owner_id uuid, action_id uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
            SELECT EXISTS (SELECT 1 FROM public.financial_transition_violations($1,$2))
        $$
    """)
    op.execute("""
        CREATE FUNCTION public.check_transaction_accepted_plan() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE identity uuid; failure text;
        BEGIN
            IF TG_TABLE_NAME='financial_actions' THEN identity:=NEW.id;
            ELSIF TG_TABLE_NAME='financial_action_transactions' THEN identity:=NEW.action_id;
            ELSIF TG_OP='INSERT' THEN identity:=NEW.confirmation_action_id;
            ELSIF NEW.ended_by_action_id IS DISTINCT FROM OLD.ended_by_action_id THEN
                identity:=NEW.ended_by_action_id;
            ELSE RETURN NULL;
            END IF;

            SELECT violation INTO failure
            FROM public.financial_transition_violations(NEW.user_id,identity)
            ORDER BY violation LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION 'Financial action does not match the accepted plan'
                    USING ERRCODE='23514', CONSTRAINT=failure;
            END IF;
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        REVOKE ALL ON FUNCTION public.financial_transition_violations(uuid,uuid),
            public.transaction_plan_violation(uuid,uuid), public.check_transaction_accepted_plan(),
            public.check_transaction_refund_original_revision(),
            public.has_transaction_action_conflict(uuid,uuid) FROM PUBLIC, financeiq_runtime
    """)
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.has_transaction_action_conflict(uuid,uuid) TO financeiq_runtime"
    )
    _replace_transition_triggers(complete_plan=True)
    op.execute(f"""
        CREATE CONSTRAINT TRIGGER financial_action_transition
        AFTER INSERT ON public.financial_actions DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.action_type IN ({_ACTIONS}))
        EXECUTE FUNCTION public.check_transaction_accepted_plan()
    """)
    op.execute("""
        CREATE TRIGGER transaction_refund_original_revision
        AFTER UPDATE ON public.transactions FOR EACH ROW
        WHEN ((OLD.kind,OLD.refund_of_transaction_id) IS DISTINCT FROM
              (NEW.kind,NEW.refund_of_transaction_id))
        EXECUTE FUNCTION public.check_transaction_refund_original_revision()
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE public.financial_actions IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        "DROP TRIGGER transaction_refund_original_revision ON public.transactions"
    )
    op.execute("DROP TRIGGER financial_action_transition ON public.financial_actions")
    _replace_transition_triggers(complete_plan=False)
    op.execute("DROP FUNCTION public.check_transaction_refund_original_revision()")
    op.execute("DROP FUNCTION public.check_transaction_accepted_plan()")
    op.execute("DROP FUNCTION public.has_transaction_action_conflict(uuid,uuid)")
    op.execute("DROP FUNCTION public.financial_transition_violations(uuid,uuid)")
    op.execute("DROP FUNCTION public.transaction_plan_violation(uuid,uuid)")
    op.execute("""
        ALTER FUNCTION public.financial_transition_violations_0019(uuid,uuid)
        RENAME TO financial_transition_violations
    """)
