"""Retire old historical window details after their original verified trace body exit."""

import sqlalchemy as sa
from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None
TABLE = "usage_window_detail_retirements"
WORK = "usage_window_detail_retirement_work"
ORIGINAL = "usage_window_snapshots"
META = ("id", "event_id", "node_id", "owner_id", "start_at", "end_at", "created_at", "fingerprint")


def pg():
    return op.get_bind().dialect.name == "postgresql"


def j(value, *path):
    if pg():
        return f"({value}::jsonb#>'{{{','.join(path)}}}')"
    return f"json_extract({value},'$.{'.'.join(path)}')"


def t(value, *path):
    if pg():
        return f"({value}::jsonb#>>'{{{','.join(path)}}}')"
    return j(value, *path)


def same(a, b):
    return f"{a} IS NOT DISTINCT FROM {b}" if pg() else f"{a} IS {b}"


def instant(value):
    return f"({value})::timestamptz" if pg() else f"julianday({value})"


def original_guard(retirement):
    fixed = " AND ".join(same("NEW." + key, "OLD." + key) for key in META)
    day = (
        "EXISTS (SELECT 1 FROM usage_day_detail_retirements r WHERE r.snapshot_id=OLD.id "
        "AND r.snapshot_fingerprint=OLD.fingerprint AND r.node_id=OLD.node_id "
        "AND NEW.canonical_snapshot=r.canonical_tombstone "
        "AND OLD.canonical_snapshot<>r.canonical_tombstone)"
    )
    legacy = (
        (
            f"EXISTS (SELECT 1 FROM {TABLE} r WHERE r.snapshot_id=OLD.id "
            "AND NEW.canonical_snapshot=r.canonical_tombstone "
            "AND OLD.canonical_snapshot<>r.canonical_tombstone)"
        )
        if retirement
        else "false"
    )
    allowed = f"({fixed}) AND (({day}) OR ({legacy}))"
    if pg():
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_windows_immutable() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN IF TG_OP='UPDATE' THEN "
            f"IF ({allowed}) THEN RETURN NEW; END IF; END IF; "
            "RAISE EXCEPTION 'usage window history is immutable' USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER windows_no_update")
        op.execute(
            f"CREATE TRIGGER windows_no_update BEFORE UPDATE ON {ORIGINAL} "
            f"WHEN NOT ({allowed}) BEGIN SELECT "
            "RAISE(ABORT,'usage window history is immutable'); END"
        )


def arrlen(value):
    return f"jsonb_array_length({value})" if pg() else f"json_array_length({value})"


def binding():
    cap, raw = "NEW.canonical_receipt", "a.canonical_snapshot"
    p = ("provenance",)
    conditions = [
        "a.id=NEW.snapshot_id",
        "a.owner_id IS NULL",
        "w.id=NEW.work_id",
        "w.state='completed'",
        "w.stage='done'",
        "previous.work_id=w.id",
        "previous.state='completed'",
        "progress.work_id=w.id",
        "progress.state IN ('ready','waiting')",
        "progress.available_at<=NEW.retired_at",
        "a.created_at<=w.updated_at",
        "NEW.retired_at>=w.updated_at",
        "seal.snapshot_id=a.id",
        "seal.plan_id=NEW.build_plan_id",
        "seal.snapshot_fingerprint=a.fingerprint",
        "d.snapshot_id=a.id",
        "d.node_id=a.node_id",
        "d.snapshot_fingerprint=a.fingerprint",
        f"{t(cap, 'assessment_scope')}='retired_legacy_window_detail'",
        f"{t(cap, 'work_id')}=w.id",
        f"{t(cap, 'plan', 'plan_id')}=w.plan_id",
        f"{t(cap, 'plan', 'definition_fingerprint')}="
        f"{t('w.canonical_request', 'definition_fingerprint')}",
        same(j(cap, "plan", "source"), j("w.canonical_request", "source")),
        f"{t(cap, 'week')}={t('w.canonical_request', 'week')}",
        f"{t(cap, 'report_fingerprint')}={t('w.canonical_request', 'report_fingerprint')}",
        f"{instant(t(cap, 'parent_completed_at'))}={instant('w.updated_at')}",
        f"{t(cap, 'build_plan_id')}=seal.plan_id",
        f"{t(cap, 'build_seal_fingerprint')}=seal.fingerprint",
        f"{t(cap, 'rollup_fingerprint')}=d.fingerprint",
        f"{t(cap, 'fingerprint')}=NEW.fingerprint",
        f"{instant(t(cap, 'retired_at'))}={instant('NEW.retired_at')}",
        f"{t(cap, *p, 'assessment_scope')}='fixed_window_snapshot_provenance'",
        f"{t(cap, *p, 'snapshot_id')}=a.id",
        f"{t(cap, *p, 'event_id')}=a.event_id",
        f"{t(cap, *p, 'snapshot_fingerprint')}=a.fingerprint",
        f"{t(raw, 'fingerprint')}=a.fingerprint",
        f"{instant(t(cap, *p, 'created_at'))}={instant('a.created_at')}",
        f"CAST({t(cap, *p, 'interval_cells')} AS BIGINT)={arrlen(j(raw, 'window', 'cells'))}",
        f"CAST({t(cap, *p, 'manifest_count')} AS BIGINT)={arrlen(j(raw, 'window', 'manifests'))}",
        f"CAST({t(cap, *p, 'selected_manifest_count')} AS BIGINT)="
        f"{arrlen(j(raw, 'request', 'manifests'))}",
        same(j("d.canonical_rollup", "query"), j(raw, "request", "query")),
        f"{t('d.canonical_rollup', 'snapshot_id')}=a.id",
        f"{t('d.canonical_rollup', 'snapshot_fingerprint')}=a.fingerprint",
        f"{t('d.canonical_rollup', 'grain')}='day'",
        f"{t('d.canonical_rollup', 'detail_scope')}='node'",
        "NOT EXISTS(SELECT 1 FROM usage_coverage_build_steps b WHERE b.plan_id=seal.plan_id)",
        "NOT EXISTS(SELECT 1 FROM usage_day_detail_retirements retired_day "
        "WHERE retired_day.snapshot_id=a.id)",
        f"{t('NEW.canonical_tombstone', 'assessment_scope')}='retired_legacy_window_detail'",
        f"{t('NEW.canonical_tombstone', 'snapshot_id')}=a.id",
        f"{t('NEW.canonical_tombstone', 'retirement_id')}=NEW.id",
        f"{t('NEW.canonical_tombstone', 'provenance_fingerprint')}={t(cap, *p, 'fingerprint')}",
    ]
    for name in (
        "query",
        "configuration",
        "source",
        "ledger",
        "identity_revision",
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
        conditions.append(same(j(cap, *p, name), j(raw, "window", name)))
    conditions.append(same(j(cap, *p, "configuration", "trace"), j(cap, "plan", "trace")))
    conditions.append(same(j(cap, *p, "query", "timezone"), j(cap, "plan", "timezone")))
    conditions.append(same(j(cap, *p, "prefix_checkpoint"), j(raw, "window", "prefix_checkpoint")))
    conditions.append(
        "NOT EXISTS(SELECT 1 FROM usage_coverage_manifests m "
        "WHERE seal.manifest_ids @> jsonb_build_array(m.id))"
        if pg()
        else "NOT EXISTS(SELECT 1 FROM json_each(seal.manifest_ids) selected "
        "JOIN usage_coverage_manifests m ON m.id=selected.value)"
    )
    for name in (
        "coverage",
        "source_prefix_complete",
        "recorded_microseconds",
        "verified_usage_microseconds",
        "total_usage_microseconds",
    ):
        conditions.append(same(j("d.canonical_rollup", name), j(raw, "window", name)))
    size = (
        "octet_length(a.canonical_snapshot)"
        if pg()
        else "length(CAST(a.canonical_snapshot AS BLOB))"
    )
    conditions.append(f"CAST({t(cap, *p, 'original_canonical_bytes')} AS BIGINT)={size}")
    return (
        f"SELECT 1 FROM {ORIGINAL} a JOIN usage_week_retention_work w ON w.id=NEW.work_id "
        "JOIN usage_segment_set_retirement_work previous ON previous.work_id=w.id "
        f"JOIN {WORK} progress ON progress.work_id=w.id "
        "JOIN usage_completed_build_seals seal ON seal.snapshot_id=a.id "
        "JOIN usage_daily_rollups d ON d.snapshot_id=a.id WHERE " + " AND ".join(conditions)
    )


def upgrade():
    op.create_table(
        WORK,
        sa.Column(
            "work_id",
            sa.String(36),
            sa.ForeignKey("usage_week_retention_work.id"),
            primary_key=True,
        ),
        sa.Column("scope_fingerprint", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failures", sa.BigInteger(), nullable=False),
        sa.Column("retired_count", sa.BigInteger(), nullable=False),
        sa.Column("removed_bytes", sa.BigInteger(), nullable=False),
        sa.Column("skipped_count", sa.BigInteger(), nullable=False),
        sa.Column("after_id", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.CheckConstraint(
            "state IN ('ready','waiting','completed','failed') AND failures>=0 AND failures<=3 "
            "AND retired_count>=0 AND skipped_count>=0 "
            "AND length(scope_fingerprint)=64 AND updated_at>=created_at "
            "AND ((state IN ('waiting','failed') AND reason IS NOT NULL) OR "
            "(state IN ('ready','completed') AND reason IS NULL)) "
            "AND ((state IN ('ready','waiting') AND available_at IS NOT NULL) OR "
            "(state IN ('completed','failed') AND available_at IS NULL))",
            name="ck_window_detail_retirement_work_state",
        ),
    )
    op.create_index("ix_window_detail_retirement_due", WORK, ["state", "available_at"])
    work_guard = (
        "OLD.state<>'completed' AND NEW.work_id=OLD.work_id "
        "AND NEW.scope_fingerprint=OLD.scope_fingerprint AND NEW.created_at=OLD.created_at "
        "AND NEW.updated_at>=OLD.updated_at AND NEW.retired_count>=OLD.retired_count "
        "AND NEW.skipped_count>=OLD.skipped_count "
        "AND (OLD.after_id IS NULL OR (NEW.after_id IS NOT NULL AND NEW.after_id>=OLD.after_id))"
    )
    byte_length = (
        (lambda value: f"octet_length({value})")
        if pg()
        else (lambda value: f"length(CAST({value} AS BLOB))")
    )
    created_rollup = t("r.canonical_receipt", "rollup_created") + ("='true'" if pg() else "=1")
    net = (
        f"CAST({t('r.canonical_receipt', 'provenance', 'original_canonical_bytes')} AS BIGINT)"
        f"-{byte_length('r.canonical_receipt')}-{byte_length('r.canonical_tombstone')}"
        f"-CASE WHEN {created_rollup} THEN {byte_length('d.canonical_rollup')} ELSE 0 END"
    )
    work_guard += (
        f" AND NEW.retired_count=(SELECT count(*) FROM {TABLE} r WHERE r.work_id=OLD.work_id)"
        f" AND NEW.removed_bytes=(SELECT coalesce(sum({net}),0) FROM {TABLE} r "
        "JOIN usage_daily_rollups d ON d.snapshot_id=r.snapshot_id WHERE r.work_id=OLD.work_id)"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_window_detail_retirement_progress() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
            f"IF ({work_guard}) THEN RETURN NEW; END IF; END IF; "
            "RAISE EXCEPTION 'derivation maintenance input is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for operation, level, suffix in (
            ("UPDATE OR DELETE", "ROW", "rows"),
            ("TRUNCATE", "STATEMENT", "truncate"),
        ):
            op.execute(
                f"CREATE TRIGGER window_detail_retirement_progress_{suffix} BEFORE {operation} "
                f"ON {WORK} FOR EACH {level} "
                "EXECUTE FUNCTION aris_window_detail_retirement_progress()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER window_detail_retirement_progress_update BEFORE UPDATE ON {WORK} "
            f"WHEN NOT ({work_guard}) BEGIN SELECT "
            "RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER window_detail_retirement_progress_delete BEFORE DELETE ON {WORK} "
            "BEGIN SELECT RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
    op.create_table(
        TABLE,
        sa.Column(
            "snapshot_id",
            sa.String(36),
            sa.ForeignKey(ORIGINAL + ".id"),
            sa.ForeignKey("usage_daily_rollups.snapshot_id"),
            primary_key=True,
        ),
        sa.Column(
            "build_plan_id",
            sa.String(36),
            sa.ForeignKey("usage_coverage_build_plans.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("id", sa.String(36), nullable=False, unique=True),
        sa.Column(
            "work_id", sa.String(36), sa.ForeignKey("usage_week_retention_work.id"), nullable=False
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_receipt", sa.Text(), nullable=False),
        sa.Column("canonical_tombstone", sa.Text(), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_receipt)>0 "
            "AND length(canonical_receipt)<=73728 AND length(canonical_tombstone)>0 "
            "AND length(canonical_tombstone)<=1024",
            name="ck_window_detail_retirement_documents",
        ),
    )
    original_guard(True)
    apply = (
        f"UPDATE {ORIGINAL} SET canonical_snapshot=NEW.canonical_tombstone "
        "WHERE id=NEW.snapshot_id;"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_window_detail_retirement_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION "
            "'historical window retirement is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for event in ("UPDATE OR DELETE", "TRUNCATE"):
            suffix = "rows" if event == "UPDATE OR DELETE" else "truncate"
            level = "ROW" if suffix == "rows" else "STATEMENT"
            op.execute(
                f"CREATE TRIGGER window_detail_retirement_{suffix} BEFORE {event} ON {TABLE} "
                f"FOR EACH {level} EXECUTE FUNCTION aris_window_detail_retirement_immutable()"
            )
        op.execute(
            "CREATE FUNCTION aris_window_detail_retirement_insert() "
            "RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN IF NOT EXISTS ({binding()}) THEN RAISE EXCEPTION "
            "'historical window retirement source differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER window_detail_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_window_detail_retirement_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_window_detail_retirement_apply() "
            "RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN {apply} IF NOT FOUND THEN RAISE EXCEPTION "
            "'historical window body is unavailable' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER window_detail_retirement_apply AFTER INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_window_detail_retirement_apply()"
        )
    else:
        for event in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER window_detail_retirement_no_{event.lower()} "
                f"BEFORE {event} ON {TABLE} "
                "BEGIN SELECT RAISE(ABORT,'historical window retirement is immutable'); END"
            )
        op.execute(
            f"CREATE TRIGGER window_detail_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) BEGIN SELECT "
            "RAISE(ABORT,'historical window retirement source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER window_detail_retirement_apply AFTER INSERT ON {TABLE} "
            f"BEGIN {apply} END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError(
            "Expired historical window bodies cannot be reconstructed; retain the new schema"
        )
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(WORK)
    if pg():
        for name in ("insert", "apply", "immutable", "progress"):
            op.execute("DROP FUNCTION aris_window_detail_retirement_" + name + "()")
