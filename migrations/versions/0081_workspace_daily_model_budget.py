"""Optional workspace daily admission settings; existing attempts remain unchanged."""

import sqlalchemy as sa
from alembic import op

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_workspace_budgets",
        sa.Column("identity_provider", sa.String(64), primary_key=True),
        sa.Column("identity_namespace", sa.String(128), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("settings", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version>0", name="ck_model_workspace_budget_version"),
        sa.CheckConstraint(
            "length(settings)>0 AND length(settings)<=1024",
            name="ck_model_workspace_budget_settings",
        ),
    )
    op.create_index("ix_model_invocations_time", "model_invocations", ["started_at", "run_id"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM model_workspace_budgets")):
        raise RuntimeError("Saved workspace model budgets prevent downgrade")
    op.drop_index("ix_model_invocations_time", table_name="model_invocations")
    op.drop_table("model_workspace_budgets")
