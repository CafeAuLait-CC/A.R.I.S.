"""Explicit sealed predecessor, without changing original source positions or reports."""

import sqlalchemy as sa
from alembic import op

revision = "0105"
down_revision = "0104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "usage_accounting_source_closures",
        sa.Column(
            "consumer_id",
            sa.String(128),
            sa.ForeignKey("usage_trace_cursors.consumer_id"),
            primary_key=True,
        ),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column(
            "successor_consumer_id",
            sa.String(128),
            sa.ForeignKey("usage_trace_cursors.consumer_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("predecessor_fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("posting_fingerprint", sa.String(64), nullable=False),
        sa.Column("successor_fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "position_record_id",
            sa.String(36),
            sa.ForeignKey("usage_trace_records.id"),
            nullable=False,
        ),
        sa.Column(
            "prefix_snapshot_id",
            sa.String(36),
            sa.ForeignKey("usage_window_snapshots.id"),
            nullable=False,
        ),
        sa.Column(
            "stream_id", sa.String(36), sa.ForeignKey("usage_coverage_streams.id"), unique=True
        ),
        sa.Column("cutover_seq", sa.BigInteger(), nullable=False),
        sa.Column("cutover_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "event_id",
            sa.String(36),
            sa.ForeignKey("domain_events.event_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("canonical_closure", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(predecessor_fingerprint)=64 AND length(successor_fingerprint)=64 "
            "AND length(posting_fingerprint)=64 AND length(fingerprint)=64 AND cutover_seq>0",
            name="ck_accounting_closure_source",
        ),
        sa.CheckConstraint(
            "cutover_at<closed_before AND closed_before<=created_at "
            "AND length(canonical_closure)>0 AND length(canonical_closure)<=524288",
            name="ck_accounting_closure_body",
        ),
    )
    op.create_index(
        "ix_accounting_closure_posting",
        "usage_accounting_source_closures",
        ["node_id", "posting_fingerprint"],
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION aris_accounting_closure_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'accounting source closure is immutable'; END $$
    """)
    op.execute("""
        CREATE TRIGGER aris_accounting_closure_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
        ON usage_accounting_source_closures FOR EACH STATEMENT
        EXECUTE FUNCTION aris_accounting_closure_immutable()
    """)
    op.execute("""
        CREATE FUNCTION aris_accounting_source_sealed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (SELECT 1 FROM usage_accounting_source_closures c
                     WHERE c.consumer_id=NEW.consumer_id)
          THEN RAISE EXCEPTION 'accounting source is sealed'; END IF;
          RETURN NEW;
        END $$
    """)
    for table, action in (
        ("usage_trace_records", "INSERT"),
        ("usage_trace_cursors", "UPDATE"),
        ("usage_coverage_streams", "INSERT OR UPDATE"),
        ("usage_source_prefix_checkpoints", "INSERT"),
    ):
        op.execute(
            f"CREATE TRIGGER aris_accounting_source_sealed BEFORE {action} ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION aris_accounting_source_sealed()"
        )
    op.execute("""
        CREATE FUNCTION aris_accounting_posting_closed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.kind='measurement' AND EXISTS (
            SELECT 1 FROM usage_accounting_source_closures c
            WHERE c.node_id=NEW.node_id AND NEW.end_at>c.cutover_at
              AND c.canonical_closure::jsonb#>'{predecessor,recording}' =
                  NEW.canonical_entry::jsonb#>'{details,configuration}'
          ) THEN RAISE EXCEPTION 'accounting posting passes sealed cutover'; END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION aris_accounting_journal_sealed() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (SELECT 1 FROM usage_accounting_source_closures c
                     WHERE c.stream_id=NEW.stream_id)
          THEN RAISE EXCEPTION 'accounting journal is sealed'; END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER aris_accounting_journal_sealed BEFORE INSERT
        ON usage_coverage_stream_steps FOR EACH ROW
        EXECUTE FUNCTION aris_accounting_journal_sealed()
    """)
    op.execute("""
        CREATE TRIGGER aris_accounting_posting_closed BEFORE INSERT ON usage_ledger_entries
        FOR EACH ROW EXECUTE FUNCTION aris_accounting_posting_closed()
    """)
    op.execute("""
        CREATE FUNCTION aris_accounting_closure_source() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE p jsonb; original usage_trace_cursors%ROWTYPE;
        BEGIN
          p := NEW.canonical_closure::jsonb;
          SELECT * INTO original FROM usage_trace_cursors
          WHERE consumer_id=NEW.consumer_id FOR UPDATE;
          IF NOT FOUND OR original.record_id<>NEW.position_record_id
            OR original.record_id IS DISTINCT FROM p#>>'{position,record_id}'
            OR original.revision IS DISTINCT FROM (p#>>'{position,revision}')::bigint
            OR original.after_seq IS DISTINCT FROM (p#>>'{position,after_seq}')::bigint
            OR original.fingerprint IS DISTINCT FROM p#>>'{position,fingerprint}'
            OR NEW.prefix_snapshot_id IS DISTINCT FROM p#>>'{successor,handoff,snapshot_id}'
            OR NOT EXISTS (
              SELECT 1 FROM usage_window_snapshots w WHERE w.id=NEW.prefix_snapshot_id
              AND w.fingerprint=p#>>'{successor,handoff,snapshot_fingerprint}'
            ) OR NOT EXISTS (
              SELECT 1 FROM usage_source_prefix_checkpoints c
              WHERE c.id=p#>>'{successor_prefix,id}'
                AND c.consumer_id=NEW.successor_consumer_id
                AND c.fingerprint=p#>>'{successor_prefix,fingerprint}'
            ) THEN RAISE EXCEPTION 'accounting closure source differs'; END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER aris_accounting_closure_source BEFORE INSERT
        ON usage_accounting_source_closures FOR EACH ROW
        EXECUTE FUNCTION aris_accounting_closure_source()
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.scalar(
        sa.select(sa.literal(1)).select_from(sa.table("usage_accounting_source_closures")).limit(1)
    ):
        raise RuntimeError("A sealed accounting source prevents downgrade")
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER aris_accounting_posting_closed ON usage_ledger_entries")
        op.execute("DROP FUNCTION aris_accounting_posting_closed()")
        op.execute("DROP TRIGGER aris_accounting_journal_sealed ON usage_coverage_stream_steps")
        op.execute("DROP FUNCTION aris_accounting_journal_sealed()")
        for table in (
            "usage_trace_records",
            "usage_trace_cursors",
            "usage_coverage_streams",
            "usage_source_prefix_checkpoints",
        ):
            op.execute(f"DROP TRIGGER aris_accounting_source_sealed ON {table}")
        op.execute("DROP FUNCTION aris_accounting_source_sealed()")
    op.drop_table("usage_accounting_source_closures")
    if bind.dialect.name == "postgresql":
        op.execute("DROP FUNCTION aris_accounting_closure_immutable()")
        op.execute("DROP FUNCTION aris_accounting_closure_source()")
