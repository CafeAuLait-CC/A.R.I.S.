"""Snapshot optional configured token rates without changing old invocation records."""

import sqlalchemy as sa
from alembic import op

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, name, constraint in (
        ("model_connections", "pricing", "ck_model_connection_pricing"),
        ("model_invocations", "pricing_snapshot", "ck_model_invocation_pricing"),
    ):
        op.add_column(
            table,
            sa.Column(
                name,
                sa.Text(),
                sa.CheckConstraint(
                    f"{name} IS NULL OR (length({name})>0 AND length({name})<=512)",
                    name=constraint,
                ),
                nullable=True,
            ),
        )


def downgrade() -> None:
    for table, name in (
        ("model_connections", "pricing"),
        ("model_invocations", "pricing_snapshot"),
    ):
        if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {table} WHERE {name} IS NOT NULL")):
            raise RuntimeError("Retained model pricing prevents downgrade")
    op.drop_column("model_invocations", "pricing_snapshot")
    op.drop_column("model_connections", "pricing")
