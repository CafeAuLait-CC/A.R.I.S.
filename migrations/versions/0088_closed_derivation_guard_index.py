"""Match closed-derivation authorization to its existing PostgreSQL index."""

import sqlalchemy as sa
from alembic import op

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None


def replace_guard(indexed):
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    original = bind.scalar(
        sa.text("SELECT pg_get_functiondef('aris_closed_auth_insert()'::regprocedure)")
    )
    if not isinstance(original, str):
        raise RuntimeError("Original closed authorization guard is unavailable")
    updated = original
    for alias in ("o", "retained"):
        old = f"({alias}.canonical_request::jsonb#>>'{{derivation_id}}')"
        new = f"({alias}.canonical_request::jsonb ->> 'derivation_id')"
        previous, replacement = (old, new) if indexed else (new, old)
        if updated.count(previous) != 1:
            raise RuntimeError("Original closed derivation guard differs; stop for review")
        updated = updated.replace(previous, replacement, 1)
    # Replace exactly the two flat-key extractions in the installed function.
    # Original source scope, anti-reference checks, row guards and trigger stay.
    op.execute(updated)


def upgrade():
    replace_guard(True)


def downgrade():
    replace_guard(False)
