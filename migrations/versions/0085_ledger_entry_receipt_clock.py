"""Match retained measurement receipt chronology to the original posting contract."""

import sqlalchemy as sa
from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None


def chronology(equality):
    if op.get_bind().dialect.name == "postgresql":
        recorded = "(e.recorded_at)::timestamptz"
        receipt = "((r.canonical_receipt::jsonb#>>'{recording,ledger,created_at}'))::timestamptz"
    else:
        recorded = "julianday(e.recorded_at)"
        receipt = "julianday(json_extract(r.canonical_receipt,'$.recording.ledger.created_at'))"
    return receipt + ("=" if equality else ">=") + recorded


def replace_guard(equality):
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        original = bind.scalar(
            sa.text(
                "SELECT pg_get_functiondef('aris_ledger_entry_retirement_insert()'::regprocedure)"
            )
        )
    else:
        original = bind.scalar(
            sa.text(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='ledger_entry_retirement_insert'"
            )
        )
    previous, replacement = chronology(not equality), chronology(equality)
    if not isinstance(original, str) or original.count(previous) != 1:
        raise RuntimeError("Original ledger entry retirement guard differs; stop for review")
    updated = original.replace(previous, replacement, 1)
    if bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER ledger_entry_retirement_insert")
    op.execute(updated)


def upgrade():
    # Change exactly one predicate in the installed 0084 guard; every source,
    # fingerprint, index, scalar and immutable-row condition remains unchanged.
    replace_guard(False)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM usage_ledger_entry_retirements")):
        raise RuntimeError("Retired ledger entry bodies require the new schema; use forward repair")
    replace_guard(True)
