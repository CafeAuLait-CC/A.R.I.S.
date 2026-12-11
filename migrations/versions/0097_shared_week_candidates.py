"""Retain audited shared-use report candidates independently of day interval detail."""

import sqlalchemy as sa
from alembic import op

revision = "0097"
down_revision = "0096"
branch_labels = None
depends_on = None

TABLE = "report_shared_week_candidates"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("source_key", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "original_report_id",
            sa.String(36),
            sa.ForeignKey("weekly_daily_coverage_results.id"),
            nullable=False,
        ),
        sa.Column(
            "audit_id", sa.String(36), sa.ForeignKey("audit_logs.id"), nullable=False, unique=True
        ),
        sa.Column("canonical_candidate", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(source_key)=64 AND "
            "length(canonical_candidate) BETWEEN 1 AND 2097152",
            name="ck_reviewed_shared_week",
        ),
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        for operations, level, suffix in (
            ("UPDATE OR DELETE", "ROW", "immutable"),
            ("TRUNCATE", "STATEMENT", "no_truncate"),
        ):
            op.execute(
                f"CREATE TRIGGER {TABLE}_{suffix} BEFORE {operations} ON {TABLE} FOR EACH {level} "
                "EXECUTE FUNCTION aris_shared_day_seal_immutable()"
            )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER {TABLE}_no_{operation.lower()} BEFORE {operation} ON {TABLE} "
                "BEGIN SELECT RAISE(ABORT,'reviewed week candidate is immutable'); END"
            )
    else:
        raise RuntimeError("unsupported shared week candidate database")


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM report_shared_week_candidates LIMIT 1")):
        raise RuntimeError("reviewed shared week candidates prevent downgrade")
    op.drop_table(TABLE)
