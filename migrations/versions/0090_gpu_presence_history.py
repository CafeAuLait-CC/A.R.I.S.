"""Save exception-only GPU inventory episodes in the existing source scan transaction."""

import sqlalchemy as sa
from alembic import op

revision = "0090"
down_revision = "0089"
branch_labels = None
depends_on = None
TABLE = "gpu_presence_incidents"
SCAN = "gpu_sampling_scan_progress"


def pg():
    return op.get_bind().dialect.name == "postgresql"


def value(raw, *path):
    return (
        f"({raw}::jsonb#>>'{{{','.join(path)}}}')"
        if pg()
        else f"json_extract({raw},'$.{'.'.join(path)}')"
    )


def json_value(raw, *path):
    return f"({raw}::jsonb#>'{{{','.join(path)}}}')" if pg() else value(raw, *path)


def same(a, b):
    return f"{a} IS NOT DISTINCT FROM {b}" if pg() else f"{a} IS {b}"


def instant(raw):
    return f"({raw})::timestamptz" if pg() else f"julianday({raw})"


def capacity(size):
    with op.batch_alter_table(SCAN) as table:
        table.drop_constraint("ck_gpu_sampling_scan_value", type_="check")
        table.create_check_constraint(
            "ck_gpu_sampling_scan_value",
            f"through_seq>=0 AND length(canonical_position) BETWEEN 1 AND {size}",
        )


def binding():
    raw = "NEW.canonical_record"
    position = "p.canonical_position"
    first = value(raw, "first_missing", "source_seq")
    last = value(raw, "last_missing", "source_seq")
    closing = (
        f"COALESCE({value(raw, 'recovery', 'source_seq')},"
        f"{value(raw, 'observation_lost', 'source_seq')},{last})"
    )
    clauses = [
        "p.node_id=NEW.node_id",
        "p.agent_id=NEW.agent_id",
        f"{value(raw, 'source', 'node_id')}=NEW.node_id",
        f"{value(raw, 'source', 'agent_id')}=NEW.agent_id",
        f"{value(raw, 'gpu', 'gpu_uuid')}=NEW.gpu_uuid",
        f"CAST({first} AS BIGINT)=NEW.first_seq",
        f"CAST({value(position, 'presence', 'first_seq')} AS BIGINT)<=NEW.first_seq",
        f"CAST({closing} AS BIGINT)<="
        f"CAST({value(position, 'presence', 'last_point', 'source_seq')} AS BIGINT)",
        f"CAST({last} AS BIGINT)>=NEW.first_seq",
        f"CAST({value(raw, 'independent_missing')} AS BIGINT) BETWEEN 1 "
        f"AND CAST({last} AS BIGINT)-NEW.first_seq+1",
        f"{instant(value(raw, 'last_missing', 'sampled_at'))}>="
        f"{instant(value(raw, 'first_missing', 'sampled_at'))}",
        f"{value(raw, 'outcome')} IN ('ongoing','recovered','observation_gap')",
    ]
    return f"SELECT 1 FROM {SCAN} p WHERE " + " AND ".join(clauses)


def upgrade():
    capacity(1048576)
    op.create_table(
        TABLE,
        sa.Column("node_id", sa.String(128), primary_key=True),
        sa.Column("agent_id", sa.String(128), primary_key=True),
        sa.Column("first_seq", sa.BigInteger(), primary_key=True),
        sa.Column("gpu_uuid", sa.String(128), primary_key=True),
        sa.Column("canonical_record", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "first_seq>0 AND length(gpu_uuid) BETWEEN 1 AND 128 "
            "AND length(canonical_record) BETWEEN 1 AND 8192",
            name="ck_gpu_presence_incident_value",
        ),
        sa.ForeignKeyConstraint(
            ["node_id", "agent_id"],
            [SCAN + ".node_id", SCAN + ".agent_id"],
            name="fk_gpu_presence_scan_source",
        ),
    )
    old, new = "OLD.canonical_record", "NEW.canonical_record"
    fixed = " AND ".join(
        same("NEW." + field, "OLD." + field)
        for field in ("node_id", "agent_id", "gpu_uuid", "first_seq")
    )
    immutable = " AND ".join(
        same(json_value(old, field), json_value(new, field))
        for field in ("source", "gpu", "previous_present", "first_missing")
    )
    allowed = (
        f"{fixed} AND {immutable} AND {value(old, 'outcome')}='ongoing' AND "
        f"CAST({value(new, 'last_missing', 'source_seq')} AS BIGINT)>="
        f"CAST({value(old, 'last_missing', 'source_seq')} AS BIGINT) AND "
        f"CAST({value(new, 'independent_missing')} AS BIGINT)>="
        f"CAST({value(old, 'independent_missing')} AS BIGINT) AND "
        f"{instant(value(new, 'last_missing', 'sampled_at'))}>="
        f"{instant(value(old, 'last_missing', 'sampled_at'))}"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_gpu_presence_guard() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN "
            "IF TG_OP IN ('INSERT','UPDATE') THEN IF NOT EXISTS (" + binding() + ") THEN "
            "RAISE EXCEPTION 'GPU presence source differs' USING ERRCODE='23000'; END IF; "
            "IF TG_OP='INSERT' THEN RETURN NEW; END IF; IF EXISTS (SELECT 1 WHERE "
            + allowed
            + ") THEN RETURN NEW; END IF; END IF; "
            "RAISE EXCEPTION 'GPU presence history is immutable' USING ERRCODE='23000'; END $$"
        )
        op.execute(
            f"CREATE TRIGGER gpu_presence_guard BEFORE INSERT OR UPDATE OR DELETE ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_gpu_presence_guard()"
        )
        op.execute(
            f"CREATE TRIGGER gpu_presence_no_truncate BEFORE TRUNCATE ON {TABLE} "
            "FOR EACH STATEMENT EXECUTE FUNCTION aris_gpu_presence_guard()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER gpu_presence_source_insert BEFORE INSERT ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) BEGIN "
            "SELECT RAISE(ABORT,'GPU presence source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER gpu_presence_source_update BEFORE UPDATE ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) OR NOT EXISTS (SELECT 1 WHERE {allowed}) BEGIN "
            "SELECT RAISE(ABORT,'GPU presence history is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER gpu_presence_no_delete BEFORE DELETE ON {TABLE} BEGIN "
            "SELECT RAISE(ABORT,'GPU presence history is immutable'); END"
        )


def downgrade():
    active = (
        "canonical_position::jsonb ? 'presence' OR canonical_position::jsonb ? 'presence_pending'"
        if pg()
        else "json_type(canonical_position,'$.presence') IS NOT NULL OR "
        "json_type(canonical_position,'$.presence_pending') IS NOT NULL"
    )
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")) or op.get_bind().scalar(
        sa.text(f"SELECT count(*) FROM {SCAN} WHERE ({active}) OR length(canonical_position)>8192")
    ):
        raise RuntimeError("GPU presence tracking requires the new schema; use forward repair")
    op.drop_table(TABLE)
    capacity(8192)
    if pg():
        op.execute("DROP FUNCTION aris_gpu_presence_guard()")
