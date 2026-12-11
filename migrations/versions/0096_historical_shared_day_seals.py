"""Retain compact, immutable evidence for explicitly reviewed historic shared intervals."""

import sqlalchemy as sa
from alembic import op

revision = "0096"
down_revision = "0095"
branch_labels = None
depends_on = None

SEALS = "usage_shared_day_seals"
CELLS = "usage_shared_day_sealed_cells"


def upgrade() -> None:
    op.create_table(
        SEALS,
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column(
            "snapshot_id", sa.String(36), sa.ForeignKey("usage_window_snapshots.id"), nullable=False
        ),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("first_seq", sa.BigInteger(), nullable=False),
        sa.Column("last_seq", sa.BigInteger(), nullable=False),
        sa.Column("sealed_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("sealed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("canonical_evidence", sa.Text(), nullable=False),
        sa.Column(
            "audit_id", sa.String(36), sa.ForeignKey("audit_logs.id"), unique=True, nullable=False
        ),
        sa.UniqueConstraint(
            "snapshot_id", "first_seq", "last_seq", name="uq_shared_day_seal_range"
        ),
        sa.UniqueConstraint("fingerprint", "snapshot_id", name="uq_shared_day_seal_snapshot"),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND first_seq>0 AND last_seq>=first_seq "
            "AND last_seq-first_seq<512",
            name="ck_shared_day_seal_source",
        ),
        sa.CheckConstraint(
            "length(canonical_evidence) BETWEEN 1 AND 2097152", name="ck_shared_day_seal_size"
        ),
    )
    op.create_table(
        CELLS,
        sa.Column("snapshot_id", sa.String(36), primary_key=True),
        sa.Column("gpu_uuid", sa.String(128), primary_key=True),
        sa.Column("start_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("seal_fingerprint", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ("seal_fingerprint", "snapshot_id"), (SEALS + ".fingerprint", SEALS + ".snapshot_id")
        ),
    )
    op.create_index(
        "ix_usage_shared_day_sealed_cells_seal_fingerprint", CELLS, ["seal_fingerprint"]
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_shared_day_seal_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'shared residency evidence is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for table in (SEALS, CELLS):
            for operation, level, suffix in (
                ("UPDATE OR DELETE", "ROW", "immutable"),
                ("TRUNCATE", "STATEMENT", "no_truncate"),
            ):
                op.execute(
                    f"CREATE TRIGGER {table}_{suffix} BEFORE {operation} ON {table} "
                    f"FOR EACH {level} EXECUTE FUNCTION aris_shared_day_seal_immutable()"
                )
    elif dialect == "sqlite":
        for table in (SEALS, CELLS):
            for operation in ("UPDATE", "DELETE"):
                op.execute(
                    f"CREATE TRIGGER {table}_no_{operation.lower()} BEFORE {operation} ON {table} "
                    "BEGIN SELECT RAISE(ABORT,'shared residency evidence is immutable'); END"
                )
    else:
        raise RuntimeError("unsupported shared residency evidence database")


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM usage_shared_day_seals LIMIT 1")):
        raise RuntimeError("historical shared residency evidence prevents downgrade")
    op.drop_table(CELLS)
    op.drop_table(SEALS)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_shared_day_seal_immutable()")
