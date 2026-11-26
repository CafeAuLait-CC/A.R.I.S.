"""Incremental day-window plans and immutable, atomic source-step journals."""

import sqlalchemy as sa
from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None
PLANS = "usage_coverage_streams"
STEPS = "usage_coverage_stream_steps"
FIXED = (
    "id",
    "event_id",
    "node_id",
    "consumer_id",
    "start_at",
    "end_at",
    "created_at",
    "fingerprint",
    "canonical_plan",
)


def upgrade() -> None:
    op.create_table(
        PLANS,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "event_id",
            sa.String(36),
            sa.ForeignKey("domain_events.event_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("consumer_id", sa.String(128), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_plan", sa.Text(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("last_step_id", sa.String(36)),
        sa.CheckConstraint("revision>=0 AND end_at>start_at", name="ck_usage_stream_range"),
        sa.CheckConstraint(
            "(revision=0 AND last_step_id IS NULL) OR (revision>0 AND last_step_id IS NOT NULL)",
            name="ck_usage_stream_cursor",
        ),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_plan)>0 AND length(canonical_plan)<=32768",
            name="ck_usage_stream_size",
        ),
    )
    op.create_index("ix_usage_stream_source", PLANS, ["node_id", "consumer_id", "start_at"])
    op.create_table(
        STEPS,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("stream_id", sa.String(36), sa.ForeignKey(PLANS + ".id"), nullable=False),
        sa.Column(
            "event_id",
            sa.String(36),
            sa.ForeignKey("domain_events.event_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("fragment_id", sa.String(36), sa.ForeignKey("usage_coverage_fragments.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_step", sa.Text(), nullable=False),
        sa.CheckConstraint("revision>0", name="ck_usage_stream_step_revision"),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_step)>0 "
            "AND length(canonical_step)<=131072",
            name="ck_usage_stream_step_size",
        ),
    )
    op.create_index("ix_usage_stream_step_revision", STEPS, ["stream_id", "revision"], unique=True)
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        fixed_new = ",".join("NEW." + field for field in FIXED)
        fixed_old = ",".join("OLD." + field for field in FIXED)
        op.execute(
            "CREATE FUNCTION aris_coverage_stream_guard() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_TABLE_NAME='usage_coverage_streams' "
            "AND TG_OP='UPDATE' THEN IF ROW("
            + fixed_new
            + ") IS NOT DISTINCT FROM ROW("
            + fixed_old
            + ") AND NEW.revision=OLD.revision+1 AND EXISTS(SELECT 1 FROM "
            "usage_coverage_stream_steps s WHERE s.id=NEW.last_step_id AND s.stream_id=OLD.id "
            "AND s.revision=NEW.revision) THEN RETURN NEW; END IF; END IF; "
            "RAISE EXCEPTION 'coverage stream journal is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for table in (PLANS, STEPS):
            op.execute(
                f"CREATE TRIGGER {table}_guard BEFORE UPDATE OR DELETE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION aris_coverage_stream_guard()"
            )
            op.execute(
                f"CREATE TRIGGER {table}_truncate BEFORE TRUNCATE ON {table} "
                "FOR EACH STATEMENT EXECUTE FUNCTION aris_coverage_stream_guard()"
            )
    elif dialect == "sqlite":
        fixed = " AND ".join("NEW." + field + " IS OLD." + field for field in FIXED)
        allowed = (
            fixed + " AND NEW.revision=OLD.revision+1 AND EXISTS(SELECT 1 FROM "
            "usage_coverage_stream_steps s WHERE s.id=NEW.last_step_id "
            "AND s.stream_id=OLD.id AND s.revision=NEW.revision)"
        )
        op.execute(
            f"CREATE TRIGGER coverage_stream_update BEFORE UPDATE ON {PLANS} "
            f"WHEN NOT ({allowed}) BEGIN "
            "SELECT RAISE(ABORT,'coverage stream journal is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER coverage_stream_delete BEFORE DELETE ON {PLANS} BEGIN "
            "SELECT RAISE(ABORT,'coverage stream journal is immutable'); END"
        )
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER coverage_stream_step_{operation.lower()} "
                f"BEFORE {operation} ON {STEPS} BEGIN "
                "SELECT RAISE(ABORT,'coverage stream journal is immutable'); END"
            )
    else:
        raise RuntimeError("unsupported coverage stream database")


def downgrade() -> None:
    if any(
        op.get_bind().scalar(sa.select(sa.func.count()).select_from(sa.table(table)))
        for table in (PLANS, STEPS)
    ):
        raise RuntimeError("coverage stream history prevents downgrade")
    op.drop_table(STEPS)
    op.drop_table(PLANS)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_coverage_stream_guard()")
