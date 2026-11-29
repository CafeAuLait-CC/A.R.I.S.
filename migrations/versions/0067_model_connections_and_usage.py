"""Persist model configuration and invocation outcomes, without storing provider secrets."""

import sqlalchemy as sa
from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_connections",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("identity_provider", sa.String(64), nullable=False),
        sa.Column("identity_namespace", sa.String(128), nullable=False),
        sa.Column("label", sa.String(96), nullable=False),
        sa.Column("configuration", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.String(36), nullable=False),
        sa.Column("shared", sa.Boolean(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version>0", name="ck_model_connection_version"),
        sa.CheckConstraint(
            "length(configuration)>0 AND length(configuration)<=16384",
            name="ck_model_connection_config",
        ),
    )
    op.create_index("ix_model_connections_owner_id", "model_connections", ["owner_id"])
    op.create_index(
        "ix_model_connections_workspace",
        "model_connections",
        ["identity_provider", "identity_namespace", "enabled"],
    )
    op.create_table(
        "model_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("identity_provider", sa.String(64), nullable=False),
        sa.Column("identity_namespace", sa.String(128), nullable=False),
        sa.Column("host_id", sa.String(64), nullable=False),
        sa.Column("client_request_id", sa.String(36), nullable=False),
        sa.Column(
            "connection_id", sa.String(36), sa.ForeignKey("model_connections.id"), nullable=False
        ),
        sa.Column("connection_version", sa.Integer(), nullable=False),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("owner_id", "client_request_id", name="uq_model_run_request"),
        sa.CheckConstraint(
            "state IN ('pending','running','completed','failed','interrupted','cancelled')",
            name="ck_model_run_state",
        ),
        sa.CheckConstraint(
            "length(prompt)>0 AND length(prompt)<=8192 AND length(answer)<=65536",
            name="ck_model_run_content",
        ),
        sa.CheckConstraint("length(input_fingerprint)=64", name="ck_model_run_input"),
    )
    op.create_index("ix_model_runs_owner_time", "model_runs", ["owner_id", "created_at"])
    op.create_index(
        "uq_model_run_active_owner",
        "model_runs",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('pending','running')"),
        sqlite_where=sa.text("state IN ('pending','running')"),
    )
    op.create_table(
        "model_invocations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("model_runs.id"), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "connection_id", sa.String(36), sa.ForeignKey("model_connections.id"), nullable=False
        ),
        sa.Column("connection_version", sa.Integer(), nullable=False),
        sa.Column("protocol", sa.String(32), nullable=False),
        sa.Column("model", sa.String(256), nullable=False),
        sa.Column("role_id", sa.String(32), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column("cost_usd", sa.Numeric(24, 9)),
        sa.Column("usage_report", sa.Text(), nullable=False),
        sa.Column("provider_request_id", sa.String(256)),
        sa.Column("response_id", sa.String(256)),
        sa.Column("error_code", sa.String(64)),
        sa.UniqueConstraint("run_id", "ordinal", name="uq_model_invocation_step"),
        sa.CheckConstraint(
            "ordinal>0 AND ordinal<=8 AND connection_version>0", name="ck_model_invocation_step"
        ),
        sa.CheckConstraint(
            "state IN ('started','completed','tool_calls','incomplete','refused',"
            "'failed','interrupted')",
            name="ck_model_invocation_state",
        ),
        sa.CheckConstraint(
            "(input_tokens IS NULL OR input_tokens>=0) "
            "AND (output_tokens IS NULL OR output_tokens>=0) "
            "AND (cost_usd IS NULL OR cost_usd>=0)",
            name="ck_model_invocation_usage",
        ),
        sa.CheckConstraint(
            "length(request_fingerprint)=64 AND length(usage_report)<=16384",
            name="ck_model_invocation_report",
        ),
    )
    op.create_index(
        "ix_model_invocations_owner_time", "model_invocations", ["owner_id", "started_at"]
    )


def downgrade() -> None:
    for name in ("model_invocations", "model_runs", "model_connections"):
        if op.get_bind().scalar(sa.select(sa.func.count()).select_from(sa.table(name))):
            raise RuntimeError("Model configuration or usage history prevents downgrade")
    op.drop_table("model_invocations")
    op.drop_table("model_runs")
    op.drop_table("model_connections")
