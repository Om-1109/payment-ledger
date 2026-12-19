"""ledger invariants: entries per payment sum to zero; append-only

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-19

1. A DEFERRABLE INITIALLY DEFERRED constraint trigger runs at COMMIT and
   checks that, for every payment_id touched, SUM(amount_paise) = 0. Deferring
   lets the app insert legs one at a time; only the committed result must
   balance. Violations raise SQLSTATE 23514 (check_violation).
   Concurrency: each transaction's check sees committed rows plus its own, so
   if every committing transaction balances on its own, the total does too.
2. BEFORE UPDATE/DELETE/TRUNCATE triggers make ledger_entries append-only.
   Corrections are new, reversing entries, never edits of history.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION ledger_check_payment_balanced() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            total numeric;
        BEGIN
            SELECT COALESCE(SUM(amount_paise), 0) INTO total
            FROM ledger_entries
            WHERE payment_id = NEW.payment_id;

            IF total <> 0 THEN
                RAISE EXCEPTION
                    'ledger entries for payment % sum to % paise, expected 0',
                    NEW.payment_id, total
                    USING ERRCODE = 'check_violation',
                          CONSTRAINT = 'ledger_entries_payment_balanced';
            END IF;
            RETURN NULL;  -- return value of AFTER triggers is ignored
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER ledger_entries_payment_balanced
        AFTER INSERT ON ledger_entries
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION ledger_check_payment_balanced();
        """
    )

    op.execute(
        """
        CREATE FUNCTION ledger_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'ledger_entries is append-only: % is not allowed', TG_OP
                USING ERRCODE = 'restrict_violation',
                      HINT = 'Post a reversing entry instead.';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER ledger_entries_no_update_delete
        BEFORE UPDATE OR DELETE ON ledger_entries
        FOR EACH ROW EXECUTE FUNCTION ledger_reject_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER ledger_entries_no_truncate
        BEFORE TRUNCATE ON ledger_entries
        FOR EACH STATEMENT EXECUTE FUNCTION ledger_reject_mutation();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER ledger_entries_no_truncate ON ledger_entries")
    op.execute("DROP TRIGGER ledger_entries_no_update_delete ON ledger_entries")
    op.execute("DROP FUNCTION ledger_reject_mutation()")
    op.execute("DROP TRIGGER ledger_entries_payment_balanced ON ledger_entries")
    op.execute("DROP FUNCTION ledger_check_payment_balanced()")
