"""Owner-scoped direct-message inbox and explicit reply delivery state."""

import sqlalchemy as sa
from alembic import op

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slack_direct_conversations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("team_id", sa.String(128), nullable=False),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(36), nullable=False),
        sa.Column("channel_id", sa.String(128), nullable=False),
        sa.Column("thread_ts", sa.String(64), nullable=False),
        sa.Column("connection_id", sa.String(36)),
        sa.Column("conversation_id", sa.String(36)),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "team_id", "user_id", "channel_id", "thread_ts", name="uq_slack_direct_scope"
        ),
        sa.CheckConstraint("version>0", name="ck_slack_direct_version"),
        sa.CheckConstraint("purpose IN ('resources','chat')", name="ck_slack_direct_purpose"),
    )
    op.create_table(
        "slack_direct_inputs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "binding_id",
            sa.String(36),
            sa.ForeignKey("slack_direct_conversations.id"),
            nullable=False,
        ),
        sa.Column("team_id", sa.String(128), nullable=False),
        sa.Column("external_id", sa.String(192), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("model_request", sa.Text(), nullable=False),
        sa.Column("run_id", sa.String(36)),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("team_id", "external_id", name="uq_slack_direct_input"),
        sa.CheckConstraint(
            "state IN ('queued','waiting_model','prepared','finished')",
            name="ck_slack_direct_input_state",
        ),
        sa.CheckConstraint(
            "length(payload)<=16384 AND length(model_request)<=16384",
            name="ck_slack_direct_input_size",
        ),
    )
    op.create_index(
        "ix_slack_direct_input_due", "slack_direct_inputs", ["state", "created_at", "id"]
    )
    op.create_table(
        "slack_direct_outputs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "input_id", sa.String(36), sa.ForeignKey("slack_direct_inputs.id"), nullable=False
        ),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("message_ts", sa.String(64)),
        sa.Column("error_code", sa.String(64)),
        sa.UniqueConstraint("input_id", "kind", name="uq_slack_direct_output"),
        sa.CheckConstraint(
            "state IN ('ready','sending','delivered','failed','uncertain')",
            name="ck_slack_direct_output_state",
        ),
        sa.CheckConstraint(
            "length(body)>0 AND length(body)<=98304", name="ck_slack_direct_output_body"
        ),
        sa.CheckConstraint("attempts>=0 AND attempts<=5", name="ck_slack_direct_output_attempts"),
    )
    op.create_index(
        "ix_slack_direct_output_due", "slack_direct_outputs", ["state", "available_at", "id"]
    )


def downgrade() -> None:
    for name in ("slack_direct_outputs", "slack_direct_inputs", "slack_direct_conversations"):
        if op.get_bind().scalar(sa.text("SELECT count(*) FROM " + name)):
            raise RuntimeError("Retained direct-message history prevents downgrade")
    op.drop_table("slack_direct_outputs")
    op.drop_table("slack_direct_inputs")
    op.drop_table("slack_direct_conversations")
