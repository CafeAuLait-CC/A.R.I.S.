"""Keep fixed day headers and exact receipts while expiring only large detail bodies."""

import sqlalchemy as sa
from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None
PROVENANCE = "usage_day_snapshot_provenance"
RECEIPTS = "usage_day_detail_retirements"
WORK = "usage_week_retention_work"
WINDOWS = "usage_window_snapshots"
META = ("id", "event_id", "node_id", "owner_id", "start_at", "end_at", "created_at", "fingerprint")


def j(value, *path):
    if op.get_bind().dialect.name == "postgresql":
        return f"({value}::jsonb#>'{{{','.join(path)}}}')"
    return f"json_extract({value},'$.{'.'.join(path)}')"


def t(value, *path):
    if op.get_bind().dialect.name == "postgresql":
        return f"({value}::jsonb#>>'{{{','.join(path)}}}')"
    return j(value, *path)


def n(value, *path):
    return f"CAST({t(value, *path)} AS BIGINT)"


def same(left, right):
    return (
        f"{left} IS NOT DISTINCT FROM {right}"
        if op.get_bind().dialect.name == "postgresql"
        else f"{left} IS {right}"
    )


def byte_length(value):
    return (
        f"octet_length({value})"
        if op.get_bind().dialect.name == "postgresql"
        else f"length(CAST({value} AS BLOB))"
    )


def instant(value):
    return (
        f"({value})::timestamptz"
        if op.get_bind().dialect.name == "postgresql"
        else f"julianday({value})"
    )


def array_length(value):
    return (
        f"jsonb_array_length({value})"
        if op.get_bind().dialect.name == "postgresql"
        else f"json_array_length({value})"
    )


def work_state(details):
    values = "'verify','proofs','payloads','receipts','done'" + (",'details'" if details else "")
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint("ck_week_retention_work_state", WORK, type_="check")
        op.create_check_constraint(
            "ck_week_retention_work_state",
            WORK,
            f"state IN ('ready','running','waiting','completed','failed') AND stage IN ({values})",
        )
    else:
        with op.batch_alter_table(WORK) as batch:
            batch.drop_constraint("ck_week_retention_work_state", type_="check")
            batch.create_check_constraint(
                "ck_week_retention_work_state",
                "state IN ('ready','running','waiting','completed','failed') "
                f"AND stage IN ({values})",
            )
        op.execute(
            f"CREATE TRIGGER retention_work_input_immutable BEFORE UPDATE ON {WORK} "
            "WHEN OLD.state='completed' OR NEW.id IS NOT OLD.id OR NEW.plan_id IS NOT OLD.plan_id "
            "OR NEW.week IS NOT OLD.week OR NEW.fingerprint IS NOT OLD.fingerprint "
            "OR NEW.canonical_request IS NOT OLD.canonical_request "
            "OR NEW.created_at IS NOT OLD.created_at "
            "BEGIN SELECT RAISE(ABORT,'retention work input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER retention_work_no_delete BEFORE DELETE ON {WORK} "
            "BEGIN SELECT RAISE(ABORT,'retention work is retained'); END"
        )


def provenance_binding():
    cap, original = "NEW.canonical_provenance", "w.canonical_snapshot"
    conditions = [
        "w.id=NEW.snapshot_id",
        "w.owner_id IS NULL",
        "w.node_id=NEW.node_id",
        "w.fingerprint=NEW.snapshot_fingerprint",
        "d.snapshot_id=w.id",
        "d.node_id=w.node_id",
        "d.snapshot_fingerprint=w.fingerprint",
        "d.fingerprint=NEW.rollup_fingerprint",
        f"{t(original, 'fingerprint')}=w.fingerprint",
        f"{t(cap, 'snapshot_id')}=w.id",
        f"{t(cap, 'snapshot_fingerprint')}=w.fingerprint",
        f"{t(cap, 'event_id')}=w.event_id",
        f"{t(cap, 'fingerprint')}=NEW.fingerprint",
        f"{t(cap, 'assessment_scope')}='fixed_day_snapshot_provenance'",
        f"{instant(t(cap, 'created_at'))}={instant('w.created_at')}",
        "NEW.saved_at>=w.created_at",
        f"{n(cap, 'interval_cells')}={array_length(j(original, 'window', 'cells'))}",
        f"{n(cap, 'manifest_count')}={array_length(j(original, 'window', 'manifests'))}",
        f"{n(cap, 'original_canonical_bytes')}={byte_length(original)}",
    ]
    for field in (
        "query",
        "configuration",
        "source",
        "ledger",
        "identity_revision",
        "prefix_checkpoint",
        "source_prefix_complete",
        "coverage",
        "recorded_microseconds",
        "verified_usage_microseconds",
        "total_usage_microseconds",
        "covered_gpu_microseconds",
        "unknown_gpu_microseconds",
        "uncovered_gpu_microseconds",
        "read_at",
    ):
        conditions.append(same(j(cap, field), j(original, "window", field)))
    return (
        f"SELECT 1 FROM {WINDOWS} w JOIN usage_daily_rollups d ON d.snapshot_id=w.id WHERE "
        + " AND ".join(conditions)
    )


def receipt_binding():
    req, rec, marker = "NEW.canonical_request", "NEW.canonical_receipt", "NEW.canonical_tombstone"
    conditions = [
        "p.snapshot_id=NEW.snapshot_id",
        "w.id=p.snapshot_id",
        "w.owner_id IS NULL",
        "w.node_id=NEW.node_id",
        "w.fingerprint=NEW.snapshot_fingerprint",
        "p.node_id=NEW.node_id",
        "p.snapshot_fingerprint=w.fingerprint",
        "p.rollup_fingerprint=NEW.rollup_fingerprint",
        "p.fingerprint=NEW.provenance_fingerprint",
        "p.saved_at<=NEW.retired_at",
        "work.id=NEW.work_id",
        "work.state='running'",
        "work.stage='details'",
        "work.lease_token=NEW.lease_token",
        "work.lease_expires_at>NEW.retired_at",
        f"{n('work.canonical_detail', 'proof_day_index')}=7",
        f"{t('work.canonical_request', 'source', 'node_id')}=NEW.node_id",
        same(
            j("work.canonical_request", "source", "agent_id"),
            j("p.canonical_provenance", "source", "query", "agent_id"),
        ),
        f"{t(req, 'node_id')}=NEW.node_id",
        f"{t(req, 'snapshot_id')}=NEW.snapshot_id",
        f"{t(req, 'id')}=NEW.id",
        f"{t(req, 'work_id')}=NEW.work_id",
        f"{t(req, 'expected_snapshot_fingerprint')}=NEW.snapshot_fingerprint",
        f"{t(req, 'expected_rollup_fingerprint')}=NEW.rollup_fingerprint",
        f"{t(req, 'expected_provenance_fingerprint')}=NEW.provenance_fingerprint",
        same(j(req, "week"), j("work.canonical_request", "week")),
        same(j(req, "timezone"), j("p.canonical_provenance", "query", "timezone")),
        same(
            j(req, "expected_report_fingerprint"), j("work.canonical_request", "report_fingerprint")
        ),
        same(
            j(rec, "request"),
            "NEW.canonical_request::jsonb"
            if op.get_bind().dialect.name == "postgresql"
            else "json(NEW.canonical_request)",
        ),
        f"{t(rec, 'fingerprint')}=NEW.fingerprint",
        f"{t(rec, 'authorizing_lease')}=NEW.lease_token",
        f"{instant(t(rec, 'retired_at'))}={instant('NEW.retired_at')}",
        same(
            j(rec, "original_canonical_bytes"),
            j("p.canonical_provenance", "original_canonical_bytes"),
        ),
        f"{n(rec, 'replacement_canonical_bytes')}={byte_length(marker)}",
        f"{t(marker, 'assessment_scope')}='retired_day_detail'",
        f"{t(marker, 'snapshot_id')}=NEW.snapshot_id",
        f"{t(marker, 'retirement_id')}=NEW.id",
        f"{t(marker, 'provenance_fingerprint')}=NEW.provenance_fingerprint",
        f"{t('w.canonical_snapshot', 'fingerprint')}=w.fingerprint",
    ]
    return (
        f"SELECT 1 FROM {PROVENANCE} p JOIN {WINDOWS} w ON w.id=p.snapshot_id "
        f"JOIN {WORK} work ON work.id=NEW.work_id WHERE " + " AND ".join(conditions)
    )


def guards():
    pg = op.get_bind().dialect.name == "postgresql"
    if pg:
        op.execute(
            "CREATE FUNCTION aris_day_detail_immutable() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RAISE EXCEPTION 'day detail history is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
    for table in (PROVENANCE, RECEIPTS):
        if pg:
            op.execute(
                f"CREATE TRIGGER day_detail_immutable BEFORE UPDATE OR DELETE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION aris_day_detail_immutable()"
            )
            op.execute(
                f"CREATE TRIGGER day_detail_no_truncate BEFORE TRUNCATE ON {table} "
                "FOR EACH STATEMENT EXECUTE FUNCTION aris_day_detail_immutable()"
            )
        else:
            for action in ("UPDATE", "DELETE"):
                op.execute(
                    f"CREATE TRIGGER {table}_{action.lower()} BEFORE {action} ON {table} "
                    "BEGIN SELECT RAISE(ABORT,'day detail history is immutable'); END"
                )
    for table, select in ((PROVENANCE, provenance_binding()), (RECEIPTS, receipt_binding())):
        if pg:
            name = "aris_" + table + "_insert"
            op.execute(
                f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                f"IF NOT EXISTS ({select}) THEN RAISE EXCEPTION 'day detail source differs' "
                "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
            )
            op.execute(
                f"CREATE TRIGGER day_detail_insert BEFORE INSERT ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {name}()"
            )
        else:
            op.execute(
                f"CREATE TRIGGER {table}_insert BEFORE INSERT ON {table} "
                f"WHEN NOT EXISTS ({select}) BEGIN SELECT "
                "RAISE(ABORT,'day detail source differs'); END"
            )
    equal = " AND ".join(same("NEW." + key, "OLD." + key) for key in META)
    allowed = (
        f"EXISTS (SELECT 1 FROM {RECEIPTS} r WHERE r.snapshot_id=OLD.id "
        "AND r.snapshot_fingerprint=OLD.fingerprint AND r.node_id=OLD.node_id "
        "AND NEW.canonical_snapshot=r.canonical_tombstone "
        "AND OLD.canonical_snapshot<>r.canonical_tombstone)"
    )
    if pg:
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_windows_immutable() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN IF TG_OP='UPDATE' AND ({equal}) AND ({allowed}) THEN RETURN NEW; END IF; "
            "RAISE EXCEPTION 'usage window history is immutable' USING ERRCODE='23000'; END $$"
        )
        op.execute(
            "CREATE FUNCTION aris_day_detail_apply() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            f"UPDATE {WINDOWS} SET canonical_snapshot=NEW.canonical_tombstone "
            "WHERE id=NEW.snapshot_id; "
            "IF NOT FOUND THEN RAISE EXCEPTION 'day detail body is unavailable' "
            "USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER day_detail_apply AFTER INSERT ON {RECEIPTS} "
            "FOR EACH ROW EXECUTE FUNCTION aris_day_detail_apply()"
        )
    else:
        op.execute("DROP TRIGGER windows_no_update")
        op.execute(
            f"CREATE TRIGGER windows_no_update BEFORE UPDATE ON {WINDOWS} "
            f"WHEN NOT (({equal}) AND ({allowed})) BEGIN SELECT "
            "RAISE(ABORT,'usage window history is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER day_detail_apply AFTER INSERT ON {RECEIPTS} BEGIN "
            f"UPDATE {WINDOWS} SET canonical_snapshot=NEW.canonical_tombstone "
            "WHERE id=NEW.snapshot_id; END"
        )


def upgrade():
    work_state(True)
    op.create_table(
        PROVENANCE,
        sa.Column(
            "snapshot_id",
            sa.String(36),
            sa.ForeignKey("usage_window_snapshots.id"),
            sa.ForeignKey("usage_daily_rollups.snapshot_id"),
            primary_key=True,
        ),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("snapshot_fingerprint", sa.String(64), nullable=False),
        sa.Column("rollup_fingerprint", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_provenance", sa.Text(), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(snapshot_fingerprint)=64 AND length(rollup_fingerprint)=64 "
            "AND length(fingerprint)=64 AND length(canonical_provenance)>0 "
            "AND length(canonical_provenance)<=65536",
            name="ck_day_provenance_documents",
        ),
    )
    op.create_table(
        RECEIPTS,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "snapshot_id",
            sa.String(36),
            sa.ForeignKey(PROVENANCE + ".snapshot_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("work_id", sa.String(36), sa.ForeignKey(WORK + ".id"), nullable=False),
        sa.Column("lease_token", sa.String(36), nullable=False),
        sa.Column("node_id", sa.String(128), nullable=False),
        *(
            sa.Column(key, sa.String(64), nullable=False)
            for key in (
                "snapshot_fingerprint",
                "rollup_fingerprint",
                "provenance_fingerprint",
                "request_fingerprint",
                "fingerprint",
            )
        ),
        *(
            sa.Column(key, sa.Text(), nullable=False)
            for key in ("canonical_request", "canonical_receipt", "canonical_tombstone")
        ),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(snapshot_fingerprint)=64 AND length(rollup_fingerprint)=64 "
            "AND length(provenance_fingerprint)=64 AND length(request_fingerprint)=64 "
            "AND length(fingerprint)=64 AND length(canonical_request)>0 "
            "AND length(canonical_request)<=4096 AND length(canonical_receipt)>0 "
            "AND length(canonical_receipt)<=8192 AND length(canonical_tombstone)>0 "
            "AND length(canonical_tombstone)<=1024",
            name="ck_day_detail_retirement_documents",
        ),
    )
    guards()


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {WORK} WHERE stage='details'")) or any(
        op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {table}"))
        for table in (PROVENANCE, RECEIPTS)
    ):
        raise RuntimeError("Retained day provenance prevents downgrade; use a forward repair")
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_windows_immutable() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN RAISE EXCEPTION 'usage window history is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER windows_no_update")
        op.execute(
            f"CREATE TRIGGER windows_no_update BEFORE UPDATE ON {WINDOWS} BEGIN SELECT "
            "RAISE(ABORT,'usage window history is immutable'); END"
        )
    op.drop_table(RECEIPTS)
    op.drop_table(PROVENANCE)
    if op.get_bind().dialect.name == "postgresql":
        for name in (
            "aris_day_detail_apply",
            "aris_" + RECEIPTS + "_insert",
            "aris_" + PROVENANCE + "_insert",
            "aris_day_detail_immutable",
        ):
            op.execute(f"DROP FUNCTION {name}()")
    work_state(False)
