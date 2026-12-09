"""Keep late-arrival validation on source metadata instead of payload heaps."""

from alembic import op

revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None


def replace_index(include: list[str]) -> None:
    op.drop_index("ix_agent_messages_source_observed", table_name="agent_messages")
    op.create_index(
        "ix_agent_messages_source_observed",
        "agent_messages",
        ["agent_id", "node_id", "observed_at"],
        postgresql_include=include,
    )


def upgrade() -> None:
    replace_index(["seq", "received_at", "id", "message_kind"])


def downgrade() -> None:
    replace_index(["seq", "received_at"])
