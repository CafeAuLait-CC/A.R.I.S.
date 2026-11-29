"""Explicit unfinished-build tombstones and a repeatable-read admission fence."""

import sqlalchemy as sa
from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None
TABLE = "usage_coverage_build_lifecycle"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("canonical_abandonment", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(state='active' AND canonical_abandonment IS NULL) OR "
            "(state='abandoned' AND canonical_abandonment IS NOT NULL "
            "AND length(canonical_abandonment)>0 AND length(canonical_abandonment)<=8192)",
            name="ck_build_lifecycle_state",
        ),
    )
    # Existing plans acquire the same durable admission fence as new targets.
    op.execute(f"INSERT INTO {TABLE}(id,state) SELECT id,'active' FROM usage_coverage_build_plans")
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_build_lifecycle_guard() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN IF TG_OP='UPDATE' AND OLD.state='active' AND NEW.state='abandoned' "
            "AND NEW.id=OLD.id THEN RETURN NEW; END IF; "
            "RAISE EXCEPTION 'build abandonment history is immutable'; END $$"
        )
        op.execute(
            f"CREATE TRIGGER aris_build_lifecycle_guard BEFORE UPDATE OR DELETE ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_build_lifecycle_guard()"
        )
        op.execute(
            f"CREATE TRIGGER aris_build_lifecycle_truncate BEFORE TRUNCATE ON {TABLE} "
            "FOR EACH STATEMENT EXECUTE FUNCTION aris_build_lifecycle_guard()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER aris_build_lifecycle_update BEFORE UPDATE ON {TABLE} "
            "WHEN NOT (OLD.state='active' AND NEW.state='abandoned' AND NEW.id=OLD.id) "
            "BEGIN SELECT RAISE(ABORT,'build abandonment history is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER aris_build_lifecycle_delete BEFORE DELETE ON {TABLE} "
            "BEGIN SELECT RAISE(ABORT,'build abandonment history is immutable'); END"
        )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE} WHERE state='abandoned'")):
        raise RuntimeError("Cannot discard saved build abandonment history; use a forward repair")
    op.drop_table(TABLE)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_build_lifecycle_guard()")
