"""Verify complete purge on the attempt event instead of on each child DELETE."""

from alembic import op

revision: str = "0023"
down_revision: str = "0022"
branch_labels = None
depends_on = None


def _install(*, check_children_on_delete: bool) -> None:
    # A child DELETE still requires the parent to be purged in the same commit.
    # Clearing content_present queues its own check for any remaining children.
    check_parent_only = (
        ""
        if check_children_on_delete
        else "IF TG_OP = 'DELETE' THEN RETURN NULL; END IF;"
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION public.check_import_purge() RETURNS trigger
        LANGUAGE plpgsql VOLATILE AS $$
        DECLARE
            target_user uuid;
            target_attempt uuid;
            present boolean;
        BEGIN
            IF TG_TABLE_NAME = 'import_attempts' THEN
                target_user := NEW.user_id;
                target_attempt := NEW.id;
            ELSE
                target_user := OLD.user_id;
                target_attempt := OLD.attempt_id;
            END IF;
            SELECT content_present INTO present FROM public.import_attempts
                WHERE user_id = target_user AND id = target_attempt;
            IF NOT FOUND OR (TG_OP = 'DELETE' AND present) THEN
                RAISE EXCEPTION 'Import cleanup must finish atomically'
                    USING ERRCODE = '23514';
            END IF;
            {check_parent_only}
            IF NOT present AND (
                EXISTS (SELECT 1 FROM public.import_movements WHERE user_id=target_user AND attempt_id=target_attempt)
                OR EXISTS (SELECT 1 FROM public.import_rows WHERE user_id=target_user AND attempt_id=target_attempt)
                OR EXISTS (SELECT 1 FROM public.import_account_mappings WHERE user_id=target_user AND attempt_id=target_attempt)
            ) THEN
                RAISE EXCEPTION 'Purged import retains child content'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END $$;
    """)


def upgrade() -> None:
    _install(check_children_on_delete=False)


def downgrade() -> None:
    _install(check_children_on_delete=True)
