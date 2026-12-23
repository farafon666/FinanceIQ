"""Bind Confirm evidence to the exact published preview."""

from pathlib import Path
from runpy import run_path
from typing import cast

from alembic import op

revision: str = "0022"
down_revision: str = "0021"
branch_labels = None
depends_on = None


def _install(*, upgraded: bool) -> None:
    previous = run_path(str(Path(__file__).with_name("0007_financial_constraints.py")))
    functions = cast(dict[str, tuple[str, str]], previous["FUNCTIONS"])
    evidence = run_path(str(Path(__file__).with_name("0010_financial_evidence.py")))
    prior_changes = cast(dict[str, tuple[str, str]], evidence["FUNCTION_CHANGES"])
    for name in (
        "financial_import_event",
        "financial_accept_guard",
        "financial_check_attempt",
        "financial_check_action",
        "financial_prepare_fact",
        "financial_action_event",
    ):
        arguments, body = functions[name]
        if name in prior_changes:
            body = _replace(body, *prior_changes[name])
        if name == "financial_prepare_fact":
            body = _preserve_fact_guard_0015(body)
        if upgraded:
            body = _upgrade_function(name, body)
        body = body.replace(
            " AS $$", " SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$", 1
        )
        op.execute(f"CREATE OR REPLACE FUNCTION public.{name}({arguments}) {body}")


def _replace(body: str, original: str, new: str) -> str:
    if body.count(original) != 1:
        raise RuntimeError("Unexpected historical import approval guard")
    return body.replace(original, new)


def _preserve_fact_guard_0015(body: str) -> str:
    # Keep the 0015 body for both directions, including offline migrations.
    prior = run_path(
        str(Path(__file__).with_name("0015_refund_unlink_category_assignment.py"))
    )
    unlink = cast(str, prior["_UNLINK_CHECK"])
    archive = cast(str, prior["_ARCHIVE_CHECK"])
    body = _replace(
        body,
        unlink,
        """        IF a.action_type='unlink_refund' AND NEW.kind<>'unclassified' THEN
            RAISE EXCEPTION 'Unlinking a refund requires unclassified state'
                USING ERRCODE='23514', CONSTRAINT='transactions_unlink_refund_unclassified';
        END IF;
"""
        + unlink,
    )
    return _replace(
        body,
        archive,
        """    IF NEW.category_id IS NOT NULL AND (
        TG_OP='INSERT' OR (NEW.category_id,NEW.category_origin,NEW.categorization_rule_id)
            IS DISTINCT FROM (OLD.category_id,OLD.category_origin,OLD.categorization_rule_id)
    )""",
    )


def _upgrade_function(name: str, body: str) -> str:
    if name == "financial_import_event":
        legacy = "OLD.preview_plan IS DISTINCT FROM a.details->'accepted_plan'"
        reviewed = "a.details#>'{accepted_plan,parameters,reviewed_preview}'"
        return _replace(
            body,
            legacy,
            f"""(CASE WHEN OLD.preview_plan ? 'source_digest' THEN
                    OLD.preview_plan IS DISTINCT FROM {reviewed}
                    OR (a.details#>'{{accepted_plan,consents}}' @> '["confirm_source"]')
                        IS NOT TRUE
                ELSE {legacy} END)""",
        )
    if name == "financial_accept_guard":
        return _replace(
            body,
            "ON saved.value->'transaction_id'=to_jsonb(m.result_transaction_id)",
            f"ON {_saved_id('saved.value')}=m.result_transaction_id AND "
            "saved.value->>'transaction_id'=m.result_transaction_id::text",
        )
    if name == "financial_prepare_fact":
        body = _replace(
            body,
            "source_attempt uuid; allowed text[];",
            "source_attempt uuid; action_attempt uuid; allowed text[];",
        )
        body = _replace(
            body,
            "a:=public.financial_action(NEW.user_id,NEW.last_action_id,ARRAY['import_confirm']);",
            """SELECT source_attempt_id INTO action_attempt FROM public.financial_actions
            WHERE user_id=NEW.user_id AND id=NEW.last_action_id AND action_type='import_confirm'
                AND xmin=pg_current_xact_id()::xid;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Financial action does not prove this change' USING ERRCODE='23514';
        END IF;""",
        )
        return _replace(
            body,
            "IF a.source_attempt_id IS DISTINCT FROM source_attempt THEN",
            "IF action_attempt IS DISTINCT FROM source_attempt THEN",
        )
    if name == "financial_action_event":
        # A per-row check needs identity and freshness only. Fetch full book
        # evidence once when checking the import action itself.
        body = _replace(
            body,
            "PERFORM public.financial_action(NEW.user_id,NEW.action_id,ARRAY[",
            """IF NOT EXISTS(SELECT 1 FROM public.financial_actions
            WHERE user_id=NEW.user_id AND id=NEW.action_id
            AND xmin=pg_current_xact_id()::xid AND action_type=ANY(ARRAY[""",
        )
        return _replace(
            body,
            "'replace_transfer','unlink_transfer','link_refund','unlink_refund','confirm_unlinked_refund']);",
            """'replace_transfer','unlink_transfer','link_refund','unlink_refund','confirm_unlinked_refund'])) THEN
            RAISE EXCEPTION 'Financial action does not prove this change' USING ERRCODE='23514';
        END IF;""",
        )
    if name == "financial_check_attempt":
        body = _replace(
            body,
            "to_jsonb(t.id)=saved->'transaction_id' AND (",
            f"t.id={_saved_id('saved')} AND t.id::text=saved->>'transaction_id' AND (",
        )
        # The row foreign key includes attempt_id. Include it in the lookup to
        # let PostgreSQL use the complete prefix of the movement-side index.
        body = body.replace(
            "WHERE m.user_id=owner AND m.row_id=r.id",
            "WHERE m.user_id=owner AND m.attempt_id=p.id AND m.row_id=r.id",
        )
    return body.replace(
        "public.financial_same_set(",
        "public.financial_import_same_set(a.details#>'{accepted_plan,parameters,reviewed_preview}' IS NOT NULL,",
    )


def _saved_id(value: str) -> str:
    return f"(CASE WHEN pg_input_is_valid({value}->>'transaction_id','uuid') THEN ({value}->>'transaction_id')::uuid END)"


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION public.financial_import_same_set(reviewed boolean, left_value jsonb, right_value jsonb)
        RETURNS boolean LANGUAGE sql IMMUTABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
            SELECT CASE WHEN NOT reviewed THEN public.financial_same_set(left_value, right_value)
                WHEN jsonb_typeof(left_value)='array' AND jsonb_typeof(right_value)='array' THEN
                    ARRAY(SELECT value FROM jsonb_array_elements(left_value) ORDER BY value)
                    = ARRAY(SELECT value FROM jsonb_array_elements(right_value) ORDER BY value)
                ELSE false END
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION public.financial_import_same_set(boolean,jsonb,jsonb) FROM PUBLIC, financeiq_runtime"
    )
    _install(upgraded=True)
    op.execute("""
        CREATE FUNCTION public.financial_insert_fact_effects() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            UPDATE public.accounts account SET facts_version=account.facts_version+added.fact_count
            FROM (
                SELECT user_id,account_id,count(*) AS fact_count
                FROM inserted_facts GROUP BY user_id,account_id
            ) added
            WHERE account.user_id=added.user_id AND account.id=added.account_id;

            UPDATE public.history_confirmations confirmation SET revocation_action_id=affected.action_id
            FROM (
                SELECT DISTINCT ON (h.user_id,h.id) h.user_id,h.id,f.last_action_id AS action_id
                FROM inserted_facts f
                JOIN public.history_confirmations h ON h.user_id=f.user_id AND h.account_id=f.account_id
                    AND h.revocation_action_id IS NULL AND f.occurred_on BETWEEN h.start_date AND h.end_date
                JOIN public.financial_actions action ON action.user_id=f.user_id AND action.id=f.last_action_id
                ORDER BY h.user_id,h.id,action.created_at,action.id
            ) affected
            WHERE confirmation.user_id=affected.user_id AND confirmation.id=affected.id
                AND confirmation.revocation_action_id IS NULL;
            RETURN NULL;
        END $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION public.financial_insert_fact_effects() FROM PUBLIC, financeiq_runtime"
    )
    op.execute("DROP TRIGGER financial_fact_effects ON public.transactions")
    op.execute("""
        CREATE TRIGGER financial_fact_effects AFTER UPDATE ON public.transactions
        FOR EACH ROW EXECUTE FUNCTION public.financial_fact_effects()
    """)
    op.execute("""
        CREATE TRIGGER financial_insert_fact_effects AFTER INSERT ON public.transactions
        REFERENCING NEW TABLE AS inserted_facts
        FOR EACH STATEMENT EXECUTE FUNCTION public.financial_insert_fact_effects()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER financial_insert_fact_effects ON public.transactions")
    op.execute("DROP FUNCTION public.financial_insert_fact_effects()")
    op.execute("DROP TRIGGER financial_fact_effects ON public.transactions")
    op.execute("""
        CREATE TRIGGER financial_fact_effects AFTER INSERT OR UPDATE ON public.transactions
        FOR EACH ROW EXECUTE FUNCTION public.financial_fact_effects()
    """)
    _install(upgraded=False)
    op.execute("DROP FUNCTION public.financial_import_same_set(boolean,jsonb,jsonb)")
