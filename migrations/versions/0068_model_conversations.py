"""Owner-scoped conversations; preserve all prior standalone questions and usage."""

import sqlalchemy as sa
from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_conversations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("identity_provider", sa.String(64), nullable=False),
        sa.Column("identity_namespace", sa.String(128), nullable=False),
        sa.Column(
            "connection_id", sa.String(36), sa.ForeignKey("model_connections.id"), nullable=False
        ),
        sa.Column("connection_boundary", sa.String(64), nullable=False),
        sa.Column("title", sa.String(96), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version>0 AND version<=2000", name="ck_model_conversation_version"),
        sa.CheckConstraint(
            "length(title)>0 AND length(title)<=96", name="ck_model_conversation_title"
        ),
        sa.CheckConstraint("length(connection_boundary)=64", name="ck_model_conversation_boundary"),
    )
    op.create_index(
        "ix_model_conversations_owner_time", "model_conversations", ["owner_id", "updated_at", "id"]
    )
    # Native ADD COLUMN keeps the existing runs table and invocation foreign keys intact.
    # SQLite cannot add a separate FK/check afterward; bind these to the new columns.
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "ALTER TABLE model_runs ADD COLUMN conversation_id VARCHAR(36) "
            "REFERENCES model_conversations(id)"
        )
        op.execute(
            "ALTER TABLE model_runs ADD COLUMN turn_index INTEGER "
            "CONSTRAINT ck_model_run_conversation_turn CHECK "
            "((conversation_id IS NULL AND turn_index IS NULL) OR "
            "(conversation_id IS NOT NULL AND turn_index IS NOT NULL "
            "AND turn_index>0 AND turn_index<=2000))"
        )
    else:
        op.add_column(
            "model_runs",
            sa.Column("conversation_id", sa.String(36), sa.ForeignKey("model_conversations.id")),
        )
        op.add_column("model_runs", sa.Column("turn_index", sa.Integer()))
        op.create_check_constraint(
            "ck_model_run_conversation_turn",
            "model_runs",
            "(conversation_id IS NULL AND turn_index IS NULL) OR "
            "(conversation_id IS NOT NULL AND turn_index IS NOT NULL "
            "AND turn_index>0 AND turn_index<=2000)",
        )
    op.add_column(
        "model_runs",
        sa.Column(
            "context_turns",
            sa.Integer(),
            sa.CheckConstraint(
                "context_turns>=0 AND context_turns<=16", name="ck_model_run_context"
            ),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "model_runs",
        sa.Column(
            "context_omitted",
            sa.Integer(),
            sa.CheckConstraint("context_omitted>=0", name="ck_model_run_context_omitted"),
            nullable=False,
            server_default="0",
        ),
    )
    op.create_index(
        "uq_model_run_conversation_turn",
        "model_runs",
        ["conversation_id", "turn_index"],
        unique=True,
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.scalar(sa.text("SELECT count(*) FROM model_conversations")) or db.scalar(
        sa.text("SELECT count(*) FROM model_runs WHERE conversation_id IS NOT NULL")
    ):
        raise RuntimeError("Model conversation history prevents downgrade")
    op.drop_index("uq_model_run_conversation_turn", table_name="model_runs")
    if db.dialect.name != "sqlite":
        op.drop_constraint("ck_model_run_conversation_turn", "model_runs", type_="check")
    for column in ("context_omitted", "context_turns", "turn_index", "conversation_id"):
        op.drop_column("model_runs", column)
    op.drop_table("model_conversations")
