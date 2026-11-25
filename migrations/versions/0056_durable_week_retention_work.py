"""Persist leased, resumable verified-week maintenance progress."""

import sqlalchemy as sa
from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None
TABLE = "usage_week_retention_work"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), nullable=False, primary_key=True),
        sa.Column("plan_id", sa.String(36), nullable=False),
        sa.Column("week", sa.Date(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_request", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("stage", sa.String(16), nullable=False),
        sa.Column("attempts", sa.BigInteger(), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_token", sa.String(36), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.Column("canonical_detail", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "attempts>=0 AND attempts<=2147483647 AND consecutive_failures>=0 AND"
            " consecutive_failures<=3 AND updated_at>=created_at",
            name="ck_week_retention_work_bounds",
        ),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_request)<=4096 AND "
            "length(canonical_request)>0 AND length(canonical_detail)<=4096",
            name="ck_week_retention_work_documents",
        ),
        sa.CheckConstraint(
            "((state='running' AND lease_token IS NOT NULL AND lease_expires_at "
            "IS NOT NULL AND available_at IS NOT NULL AND "
            "available_at=lease_expires_at AND lease_expires_at>updated_at) OR "
            "(state<>'running' AND lease_token IS NULL AND lease_expires_at IS "
            "NULL))",
            name="ck_week_retention_work_lease",
        ),
        sa.CheckConstraint(
            "((state IN ('completed','failed') AND available_at IS NULL) OR "
            "(state IN ('ready','running','waiting') AND available_at IS NOT NULL"
            " AND available_at>=created_at)) AND ((state='completed' AND "
            "stage='done') OR (state<>'completed' AND stage<>'done')) AND ((state"
            " IN ('waiting','failed') AND reason IS NOT NULL) OR (state IN "
            "('ready','running','completed') AND reason IS NULL))",
            name="ck_week_retention_work_outcome",
        ),
        sa.CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') AND "
            "stage IN ('verify','proofs','payloads','receipts','done')",
            name="ck_week_retention_work_state",
        ),
    )
    op.create_index("ix_week_retention_work_due", TABLE, ["state", "available_at"])
    op.create_index("ix_week_retention_work_plan_week", TABLE, ["plan_id", "week"], unique=True)
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_retention_work_input_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP<>'UPDATE' THEN "
            "RAISE EXCEPTION 'retention work is retained' USING ERRCODE='23000'; END IF; "
            "IF OLD.state='completed' OR "
            "ROW(NEW.id,NEW.plan_id,NEW.week,NEW.fingerprint,NEW.canonical_request,NEW.created_at) "
            "IS DISTINCT FROM "
            "ROW(OLD.id,OLD.plan_id,OLD.week,OLD.fingerprint,OLD.canonical_request,OLD.created_at) "
            "THEN RAISE EXCEPTION 'retention work input is immutable' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER retention_work_immutable BEFORE UPDATE OR DELETE ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_retention_work_input_immutable()"
        )
        op.execute(
            f"CREATE TRIGGER retention_work_no_truncate BEFORE TRUNCATE ON {TABLE} "
            "FOR EACH STATEMENT EXECUTE FUNCTION aris_retention_work_input_immutable()"
        )
    elif op.get_bind().dialect.name == "sqlite":
        op.execute(
            f"CREATE TRIGGER retention_work_input_immutable BEFORE UPDATE ON {TABLE} "
            "WHEN OLD.state='completed' OR NEW.id IS NOT OLD.id OR NEW.plan_id IS NOT OLD.plan_id "
            "OR NEW.week IS NOT OLD.week OR NEW.fingerprint IS NOT OLD.fingerprint "
            "OR NEW.canonical_request IS NOT OLD.canonical_request OR "
            "NEW.created_at IS NOT OLD.created_at "
            "BEGIN SELECT RAISE(ABORT,'retention work input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER retention_work_no_delete BEFORE DELETE ON {TABLE} "
            "BEGIN SELECT RAISE(ABORT,'retention work is retained'); END"
        )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError("Cannot discard durable retention work; use a forward repair")
    op.drop_table(TABLE)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_retention_work_input_immutable()")
