"""Persist compact verified source-window captures without retaining replay bodies."""

import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None
TABLE = "usage_coverage_fragments"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "event_id",
            sa.String(36),
            sa.ForeignKey("domain_events.event_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("consumer_id", sa.String(128), nullable=False),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("configuration_fingerprint", sa.String(64), nullable=False),
        sa.Column("source_revision", sa.BigInteger(), nullable=False),
        sa.Column("ledger_revision", sa.BigInteger(), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_fragment", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "source_revision>0 AND ledger_revision>=0 AND end_at>start_at",
            name="ck_usage_fragment_range",
        ),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(configuration_fingerprint)=64 "
            "AND length(canonical_fragment)>0 AND length(canonical_fragment)<=4194304",
            name="ck_usage_fragment_size",
        ),
    )
    op.create_index(
        "ix_usage_fragment_source", TABLE, ["consumer_id", "source_revision", "start_at"]
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_usage_fragment_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'usage fragment is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        op.execute(
            f"CREATE TRIGGER usage_fragments_immutable BEFORE UPDATE OR DELETE ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_usage_fragment_immutable()"
        )
        op.execute(
            f"CREATE TRIGGER usage_fragments_no_truncate BEFORE TRUNCATE ON {TABLE} "
            "FOR EACH STATEMENT EXECUTE FUNCTION aris_usage_fragment_immutable()"
        )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER usage_fragments_no_{operation.lower()} "
                f"BEFORE {operation} ON {TABLE} BEGIN "
                "SELECT RAISE(ABORT,'usage fragment is immutable'); END"
            )
    else:
        raise RuntimeError("unsupported coverage fragment database")


def downgrade() -> None:
    if op.get_bind().scalar(sa.select(sa.func.count()).select_from(sa.table(TABLE))):
        raise RuntimeError("coverage fragment history prevents downgrade")
    op.drop_table(TABLE)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_usage_fragment_immutable()")
