"""Persist reviewed data-only workflows and their administrator lifecycle history."""

import sqlalchemy as sa
from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "read_workflow_registry",
        sa.Column("namespace", sa.String(128), primary_key=True),
        sa.Column("plugin_id", sa.String(87), primary_key=True),
        sa.Column("manifest", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('enabled','disabled','removed')", name="ck_read_workflow_state"
        ),
        sa.CheckConstraint(
            "revision>0 AND updated_at>=created_at", name="ck_read_workflow_revision"
        ),
        sa.CheckConstraint(
            "length(manifest)>0 AND length(manifest)<=32768 AND length(fingerprint)=64",
            name="ck_read_workflow_manifest",
        ),
    )
    op.create_index(
        "ix_read_workflow_registry_state",
        "read_workflow_registry",
        ["namespace", "state", "plugin_id"],
    )
    op.create_table(
        "read_workflow_history",
        sa.Column("command_id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("plugin_id", sa.String(87), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.String(36), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("result_fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_result", sa.Text(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["namespace", "plugin_id"],
            ["read_workflow_registry.namespace", "read_workflow_registry.plugin_id"],
            name="fk_read_workflow_history_registry",
        ),
        sa.UniqueConstraint("namespace", "plugin_id", "revision", name="uq_read_workflow_history"),
        sa.CheckConstraint("revision>0", name="ck_read_workflow_history_revision"),
        sa.CheckConstraint("action IN ('saved','state_changed')", name="ck_read_workflow_action"),
        sa.CheckConstraint(
            "length(request_fingerprint)=64 AND length(result_fingerprint)=64 "
            "AND length(canonical_result)>0 AND length(canonical_result)<=65536",
            name="ck_read_workflow_history_content",
        ),
    )


def downgrade() -> None:
    for table in ("read_workflow_history", "read_workflow_registry"):
        if op.get_bind().scalar(sa.text("SELECT count(*) FROM " + table)):
            raise RuntimeError("Retained workflow registrations prevent downgrade")
    op.drop_table("read_workflow_history")
    op.drop_table("read_workflow_registry")
