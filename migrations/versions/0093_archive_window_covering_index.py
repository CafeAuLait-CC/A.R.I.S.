"""Cover exact source/time metadata reads without scanning archived payload heaps."""

from alembic import op

revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_agent_messages_source_observed",
        "agent_messages",
        ["agent_id", "node_id", "observed_at"],
        postgresql_include=["seq", "received_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_agent_messages_source_observed", table_name="agent_messages")
