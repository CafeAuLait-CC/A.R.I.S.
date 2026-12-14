"""Own scheduled read declarations and finite execution leases; no existing-row rewrite."""

import sqlalchemy as sa
from alembic import op

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "read_workflow_subscriptions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("command_id", sa.String(36), sa.ForeignKey("commands.id"), nullable=False),
        sa.Column("name", sa.String(96), nullable=False),
        sa.Column("canonical_request", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_due_at", sa.DateTime(timezone=True)),
        sa.Column("next_ordinal", sa.BigInteger(), nullable=False),
        sa.Column("skipped", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(64)),
        sa.Column("last_run_id", sa.String(36)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("command_id", name="uq_read_subscription_command"),
        sa.CheckConstraint(
            "state IN ('active','stopped','paused','completed')", name="ck_read_subscription_state"
        ),
        sa.CheckConstraint(
            "version>=1 AND next_ordinal>=0 AND skipped>=0 AND updated_at>=created_at",
            name="ck_read_subscription_progress",
        ),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_request)>0 "
            "AND length(canonical_request)<=32768 AND length(name)>0 AND length(name)<=96",
            name="ck_read_subscription_body",
        ),
        sa.CheckConstraint(
            "(state='active' AND next_due_at IS NOT NULL) OR "
            "(state<>'active' AND next_due_at IS NULL)",
            name="ck_read_subscription_deadline",
        ),
    )
    op.create_index(
        "ix_read_subscription_owner",
        "read_workflow_subscriptions",
        ["namespace", "owner_id", "created_at", "id"],
    )
    op.create_table(
        "read_workflow_subscription_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "subscription_id",
            sa.String(36),
            sa.ForeignKey("read_workflow_subscriptions.id"),
            nullable=False,
        ),
        sa.Column("ordinal", sa.BigInteger(), nullable=False),
        sa.Column("definition_fingerprint", sa.String(64), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_token", sa.String(36)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(64)),
        sa.Column("canonical_result", sa.Text()),
        sa.Column("result_fingerprint", sa.String(64)),
        sa.Column("notice_event_id", sa.String(36)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("subscription_id", "ordinal", name="uq_read_subscription_occurrence"),
        sa.UniqueConstraint("notice_event_id", name="uq_read_subscription_notice"),
        sa.CheckConstraint(
            "state IN ('pending','running','retry','ready','unavailable','cancelled','skipped')",
            name="ck_read_subscription_run_state",
        ),
        sa.CheckConstraint(
            "ordinal>=0 AND version>=1 AND attempts>=0 AND attempts<=3 "
            "AND updated_at>=created_at AND available_at>=created_at",
            name="ck_read_subscription_run_progress",
        ),
        sa.CheckConstraint(
            "length(definition_fingerprint)=64 "
            "AND ((canonical_result IS NULL AND result_fingerprint IS NULL) OR "
            "(canonical_result IS NOT NULL AND result_fingerprint IS NOT NULL "
            "AND length(canonical_result)>0 AND length(canonical_result)<=16384 "
            "AND length(result_fingerprint)=64))",
            name="ck_read_subscription_run_body",
        ),
        sa.CheckConstraint(
            "(state='ready' AND canonical_result IS NOT NULL AND read_at IS NOT NULL "
            "AND notice_event_id IS NOT NULL) OR (state<>'ready' AND canonical_result IS NULL "
            "AND result_fingerprint IS NULL AND read_at IS NULL AND notice_event_id IS NULL)",
            name="ck_read_subscription_run_ready",
        ),
        sa.CheckConstraint(
            "(state='running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR "
            "(state<>'running' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_read_subscription_run_lease",
        ),
    )
    op.create_index(
        "ix_read_subscription_run_due",
        "read_workflow_subscription_runs",
        ["state", "available_at", "lease_expires_at", "id"],
    )
    op.create_index(
        "ix_read_subscription_run_history",
        "read_workflow_subscription_runs",
        ["subscription_id", "ordinal"],
    )
    if op.get_bind().dialect.name == "postgresql":
        for table, fields in (
            (
                "read_workflow_subscriptions",
                "id namespace owner_id command_id name canonical_request "
                "fingerprint first_at created_at",
            ),
            (
                "read_workflow_subscription_runs",
                "id subscription_id ordinal definition_fingerprint scheduled_for created_at",
            ),
        ):
            name = (
                "aris_"
                + (
                    "read_subscription"
                    if table.endswith("subscriptions")
                    else "read_subscription_run"
                )
                + "_fixed"
            )
            old = ",".join("OLD." + field for field in fields.split())
            new = ",".join("NEW." + field for field in fields.split())
            op.execute(
                f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN IF ROW({new}) IS DISTINCT FROM ROW({old}) THEN "
                "RAISE EXCEPTION 'subscription definition is immutable'; END IF; RETURN NEW; END $$"
            )
            op.execute(
                f"CREATE TRIGGER {name} BEFORE UPDATE ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {name}()"
            )


def downgrade() -> None:
    bind = op.get_bind()
    if any(
        bind.scalar(sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1))
        for table in ("read_workflow_subscriptions", "read_workflow_subscription_runs")
    ):
        raise RuntimeError("Saved workflow subscriptions prevent downgrade")
    op.drop_table("read_workflow_subscription_runs")
    op.drop_table("read_workflow_subscriptions")
    if bind.dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_read_subscription_run_fixed()")
        op.execute("DROP FUNCTION aris_read_subscription_fixed()")
