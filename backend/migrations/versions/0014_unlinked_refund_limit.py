"""Check the latest historical original when confirming an unlinked refund."""

from alembic import op

revision: str = "0014"
down_revision: str = "0013"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION public.financial_check_unlinked_refund_limit() RETURNS trigger
        LANGUAGE plpgsql VOLATILE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE available_amount numeric;
        BEGIN
            -- Pick the latest recorded original before testing whether it is active.
            SELECT abs(original.amount) - (
                SELECT coalesce(sum(abs(refund.amount)), 0)
                FROM public.transactions refund
                WHERE refund.user_id=NEW.user_id AND refund.refund_of_transaction_id=original.id
                    AND refund.cancelled_by_id IS NULL AND refund.id<>NEW.id
            ) INTO available_amount
            FROM (
                SELECT (audit.after_state->>'refund_of_transaction_id')::uuid AS original_id
                FROM public.financial_action_transactions audit
                WHERE audit.user_id=NEW.user_id AND audit.transaction_id=NEW.id
                    AND audit.after_state->>'refund_of_transaction_id' IS NOT NULL
                    AND (audit.after_state->>'revision')::bigint<=OLD.revision
                ORDER BY (audit.after_state->>'revision')::bigint DESC
                LIMIT 1
            ) latest
            JOIN public.transactions original
                ON original.user_id=NEW.user_id AND original.id=latest.original_id
            WHERE original.cancelled_by_id IS NULL;

            IF abs(NEW.amount)>available_amount THEN
                RAISE EXCEPTION 'Unlinked refund exceeds the historical original limit'
                    USING ERRCODE='23514', CONSTRAINT='transactions_unlinked_refund_historical_limit';
            END IF;
            RETURN NULL;
        END
        $$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION public.financial_check_unlinked_refund_limit() "
        "FROM PUBLIC, financeiq_runtime"
    )
    op.execute("""
        CREATE TRIGGER financial_unlinked_refund_limit
        AFTER UPDATE ON public.transactions
        FOR EACH ROW WHEN (
            NEW.kind='refund' AND NEW.refund_of_transaction_id IS NULL
            AND NEW.cancelled_by_id IS NULL
            AND (OLD.kind,OLD.refund_of_transaction_id)
                IS DISTINCT FROM (NEW.kind,NEW.refund_of_transaction_id)
        )
        EXECUTE FUNCTION public.financial_check_unlinked_refund_limit()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER financial_unlinked_refund_limit ON public.transactions")
    op.execute("DROP FUNCTION public.financial_check_unlinked_refund_limit()")
