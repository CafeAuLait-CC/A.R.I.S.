"""Store explicit immutable known maintenance ranges, without creating calendar facts."""

import sqlalchemy as sa
from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reservation_maintenance_calendars",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("namespace", sa.String(256), nullable=False),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("gpu_uuid", sa.String(128), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column(
            "previous_id", sa.String(36), sa.ForeignKey("reservation_maintenance_calendars.id")
        ),
        sa.Column("published_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("command_id", sa.String(36), sa.ForeignKey("commands.id"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_calendar", sa.Text(), nullable=False),
        sa.UniqueConstraint("namespace", "gpu_uuid", "revision", name="uq_maintenance_revision"),
        sa.UniqueConstraint("command_id", "gpu_uuid", name="uq_maintenance_command_gpu"),
        sa.CheckConstraint(
            "revision>0 AND ((revision=1 AND previous_id IS NULL) OR "
            "(revision>1 AND previous_id IS NOT NULL))",
            name="ck_maintenance_revision",
        ),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_calendar)>0 "
            "AND length(canonical_calendar)<=65536",
            name="ck_maintenance_size",
        ),
    )
    op.create_index(
        "ix_reservation_maintenance_calendars_node_id",
        "reservation_maintenance_calendars",
        ["node_id"],
    )
    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION aris_maintenance_immutable() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RAISE EXCEPTION 'maintenance history is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        op.execute(
            "CREATE TRIGGER maintenance_immutable BEFORE UPDATE OR DELETE ON "
            "reservation_maintenance_calendars FOR EACH ROW "
            "EXECUTE FUNCTION aris_maintenance_immutable()"
        )
        op.execute(
            "CREATE TRIGGER maintenance_no_truncate BEFORE TRUNCATE ON "
            "reservation_maintenance_calendars FOR EACH STATEMENT "
            "EXECUTE FUNCTION aris_maintenance_immutable()"
        )
    elif dialect == "sqlite":
        for operation in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER maintenance_no_{operation.lower()} BEFORE {operation} "
                "ON reservation_maintenance_calendars BEGIN "
                "SELECT RAISE(ABORT,'maintenance history is immutable'); END"
            )
    else:
        raise RuntimeError("unsupported maintenance database")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.select(sa.func.count()).select_from(sa.table("reservation_maintenance_calendars"))
    ):
        raise RuntimeError("maintenance history prevents downgrade")
    op.drop_table("reservation_maintenance_calendars")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_maintenance_immutable()")
