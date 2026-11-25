"""Persist continuous GPU sampling faults independently from expiring raw packets."""

import sqlalchemy as sa
from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, field, check, key in (
        ("gpu_sampling_incidents", "canonical_record", "first_seq > 0", "first_seq"),
        ("gpu_sampling_scan_progress", "canonical_position", "through_seq >= 0", "through_seq"),
    ):
        op.create_table(
            table,
            sa.Column("node_id", sa.String(128), primary_key=True),
            sa.Column("agent_id", sa.String(128), primary_key=True),
            sa.Column(key, sa.BigInteger(), primary_key=key == "first_seq", nullable=False),
            sa.Column(field, sa.Text(), nullable=False),
            sa.CheckConstraint(
                check + f" AND length({field}) BETWEEN 1 AND 8192",
                name="ck_gpu_sampling_incident_value"
                if key == "first_seq"
                else "ck_gpu_sampling_scan_value",
            ),
        )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION protect_gpu_sampling_history() RETURNS trigger AS $$
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    IF OLD.canonical_record::json->>'outcome' = 'ongoing'
                       AND NEW.node_id = OLD.node_id AND NEW.agent_id = OLD.agent_id
                       AND NEW.first_seq = OLD.first_seq THEN RETURN NEW; END IF;
                END IF;
                RAISE EXCEPTION 'GPU sampling history is immutable after closure';
            END; $$ LANGUAGE plpgsql
        """)
        op.execute(
            "CREATE TRIGGER gpu_sampling_history_guard BEFORE UPDATE OR DELETE "
            "ON gpu_sampling_incidents FOR EACH ROW "
            "EXECUTE FUNCTION protect_gpu_sampling_history()"
        )
        op.execute(
            "CREATE TRIGGER gpu_sampling_history_truncate_guard BEFORE TRUNCATE "
            "ON gpu_sampling_incidents FOR EACH STATEMENT "
            "EXECUTE FUNCTION protect_gpu_sampling_history()"
        )
    else:
        op.execute("""CREATE TRIGGER gpu_sampling_history_guard BEFORE UPDATE
            ON gpu_sampling_incidents
            WHEN json_extract(OLD.canonical_record,'$.outcome') <> 'ongoing'
             OR NEW.node_id <> OLD.node_id OR NEW.agent_id <> OLD.agent_id
             OR NEW.first_seq <> OLD.first_seq
            BEGIN SELECT RAISE(ABORT,'GPU sampling history is immutable after closure'); END""")
        op.execute("""CREATE TRIGGER gpu_sampling_history_delete_guard BEFORE DELETE
            ON gpu_sampling_incidents
            BEGIN SELECT RAISE(ABORT,'GPU sampling history is immutable after closure'); END""")


def downgrade() -> None:
    db = op.get_bind()
    if any(
        db.scalar(sa.text(f"SELECT 1 FROM {table} LIMIT 1")) is not None
        for table in ("gpu_sampling_scan_progress", "gpu_sampling_incidents")
    ):
        raise RuntimeError("GPU sampling history prevents downgrade; preserve its recorded facts")
    op.drop_table("gpu_sampling_scan_progress")
    op.drop_table("gpu_sampling_incidents")
    if db.dialect.name == "postgresql":
        op.execute("DROP FUNCTION protect_gpu_sampling_history()")
