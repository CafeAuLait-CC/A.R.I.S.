"""Keep original dialogues intact while adding optional owner lifecycle boundaries."""

import sqlalchemy as sa
from alembic import op

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Inline column checks also support SQLite without rebuilding a referenced parent table.
    op.add_column(
        "model_conversations",
        sa.Column(
            "dialogue_limits",
            sa.Text(),
            sa.CheckConstraint(
                "dialogue_limits IS NULL OR "
                "(length(dialogue_limits)>0 AND length(dialogue_limits)<=512)",
                name="ck_model_dialogue_limits",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "model_conversations", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "model_conversations",
        sa.Column(
            "closed_reason",
            sa.String(32),
            sa.CheckConstraint(
                "(closed_at IS NULL AND closed_reason IS NULL) OR "
                "(closed_at IS NOT NULL AND closed_reason IS NOT NULL "
                "AND closed_reason='owner_ended' AND closed_at>=created_at)",
                name="ck_model_dialogue_closed",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM model_conversations WHERE dialogue_limits IS NOT NULL "
            "OR closed_at IS NOT NULL OR closed_reason IS NOT NULL"
        )
    ):
        raise RuntimeError("Retained dialogue lifecycle boundaries prevent downgrade")
    op.drop_column("model_conversations", "closed_reason")
    op.drop_column("model_conversations", "closed_at")
    op.drop_column("model_conversations", "dialogue_limits")
