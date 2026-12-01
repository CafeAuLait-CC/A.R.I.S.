"""Retire old original trace bodies after verified natural-week source exit."""

import sqlalchemy as sa
from alembic import op

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None
TABLE = "usage_trace_retirements"
WORK = "usage_trace_retirement_work"
ORIGINAL = "usage_trace_records"
META = (
    "id",
    "event_id",
    "consumer_id",
    "revision",
    "after_seq",
    "source_count",
    "created_at",
    "fingerprint",
)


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
    allowed = (
        f"({fixed}) AND EXISTS (SELECT 1 FROM {TABLE} r WHERE r.record_id=OLD.id "
        "AND NEW.canonical_record=r.canonical_tombstone "
        "AND OLD.canonical_record<>r.canonical_tombstone)"
        if retirement
        else "false"
    )
    if pg():
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_usage_trace_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
            + f"IF ({allowed}) THEN RETURN NEW; END IF; END IF; "
            + "RAISE EXCEPTION 'usage candidate trace history is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER usage_trace_records_no_update")
        op.execute(
            f"CREATE TRIGGER usage_trace_records_no_update BEFORE UPDATE ON {ORIGINAL} "
            f"WHEN NOT ({allowed}) BEGIN SELECT "
            "RAISE(ABORT,'usage candidate trace history is immutable'); END"
        )


def arrlen(value):
    return f"jsonb_array_length({value})" if pg() else f"json_array_length({value})"


def binding():
    cap = "NEW.canonical_receipt"
    p = ("provenance",)
    receipt = (*p, "receipt")
    position = (*receipt, "position")
    raw = "a.canonical_record"
    conditions = [
        "a.id=NEW.record_id",
        "w.id=NEW.work_id",
        "w.state='completed'",
        "w.stage='done'",
        "previous.work_id=w.id",
        "previous.state='completed'",
        "progress.work_id=w.id",
        "progress.state IN ('ready','waiting')",
        "progress.available_at<=NEW.retired_at",
        "a.consumer_id=c.consumer_id",
        "a.revision<c.revision-1",
        "a.created_at<=w.updated_at",
        f"{t(cap, 'assessment_scope')}='retired_trace_artifact'",
        f"{t(cap, 'work_id')}=w.id",
        f"{t(cap, 'work_fingerprint')}=w.fingerprint",
        f"{t(cap, 'week')}=CAST(w.week AS TEXT)",
        f"{t(cap, 'plan', 'definition_fingerprint')}="
        f"{t('w.canonical_request', 'definition_fingerprint')}",
        f"{t(cap, 'plan', 'plan_id')}=w.plan_id",
        same(j(cap, "plan", "source"), j("w.canonical_request", "source")),
        f"{t(cap, 'fingerprint')}=NEW.fingerprint",
        f"{instant(t(cap, 'retired_at'))}={instant('NEW.retired_at')}",
        f"{t(cap, *receipt, 'id')}=a.id",
        f"{t(cap, *receipt, 'event_id')}=a.event_id",
        f"{t(cap, *position, 'record_id')}=a.id",
        f"{t(cap, *position, 'fingerprint')}=a.fingerprint",
        f"CAST({t(cap, *position, 'revision')} AS BIGINT)=a.revision",
        f"CAST({t(cap, *position, 'after_seq')} AS BIGINT)=a.after_seq",
        f"{t(cap, *position, 'configuration', 'consumer_id')}=a.consumer_id",
        f"CAST({t(cap, *receipt, 'source_count')} AS BIGINT)=a.source_count",
        f"{instant(t(cap, *position, 'recorded_at'))}={instant('a.created_at')}",
        f"{t(raw, 'fingerprint')}=a.fingerprint",
        f"{t(raw, 'event_id')}=a.event_id",
        same(j(cap, *p, "request"), j(raw, "request")),
        same(j(cap, *p, "context"), j(raw, "context")),
        same(j(cap, *p, "before"), j(raw, "before")),
        same(j(cap, *position, "configuration"), j(raw, "before", "configuration")),
        same(j(cap, *position, "trace"), j(raw, "after_trace")),
        same(j(cap, *position, "residency"), j(raw, "after_residency")),
        same(j(cap, *receipt, "page_state"), j(raw, "page_state")),
        same(j(cap, *receipt, "missing_seq"), j(raw, "missing_seq")),
        f"CAST({t(cap, *receipt, 'closed_run_count')} AS BIGINT)={arrlen(j(raw, 'closed_runs'))}",
        f"{t(cap, 'prefix', 'id')}=x.id",
        f"{t(cap, 'prefix', 'fingerprint')}=x.fingerprint",
        f"{t(cap, 'prefix', 'configuration_fingerprint')}=x.configuration_fingerprint",
        f"CAST({t(cap, 'prefix', 'through_revision')} AS BIGINT)=x.through_revision",
        "x.consumer_id=a.consumer_id",
        "x.through_revision>=a.revision",
        f"CAST({t(cap, 'source_retired_through_seq')} AS BIGINT)>=a.after_seq",
        f"{t('NEW.canonical_tombstone', 'assessment_scope')}='retired_trace_artifact'",
        f"{t('NEW.canonical_tombstone', 'record_id')}=a.id",
        f"{t('NEW.canonical_tombstone', 'retirement_id')}=NEW.id",
        f"{t('NEW.canonical_tombstone', 'provenance_fingerprint')}={t(cap, *p, 'fingerprint')}",
    ]
    size = (
        "octet_length(a.canonical_record)" if pg() else "length(CAST(a.canonical_record AS BLOB))"
    )
    conditions.append(f"CAST({t(cap, 'original_canonical_bytes')} AS BIGINT)={size}")
    return (
        f"SELECT 1 FROM {ORIGINAL} a JOIN usage_week_retention_work w ON w.id=NEW.work_id "
        "JOIN usage_acceptance_retirement_work previous ON previous.work_id=w.id "
        f"JOIN {WORK} progress ON progress.work_id=w.id "
        "JOIN usage_trace_cursors c ON c.consumer_id=a.consumer_id "
        "JOIN usage_pipeline_batches b ON b.id=a.id "
        f"JOIN usage_source_prefix_checkpoints x ON x.id={t(cap, 'prefix', 'id')} WHERE "
        + " AND ".join(conditions)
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
        sa.Column("after_revision", sa.BigInteger(), nullable=True),
        sa.Column("after_id", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.CheckConstraint(
            "state IN ('ready','waiting','completed','failed') AND failures>=0 AND failures<=3 "
            "AND retired_count>=0 AND removed_bytes>=0 AND skipped_count>=0 "
            "AND length(scope_fingerprint)=64 AND updated_at>=created_at "
            "AND (after_revision IS NULL OR after_revision>=1) "
            "AND ((after_revision IS NULL AND after_id IS NULL) OR "
            "(after_revision IS NOT NULL AND after_id IS NOT NULL)) "
            "AND ((state IN ('waiting','failed') AND reason IS NOT NULL) OR "
            "(state IN ('ready','completed') AND reason IS NULL)) "
            "AND ((state IN ('ready','waiting') AND available_at IS NOT NULL) OR "
            "(state IN ('completed','failed') AND available_at IS NULL))",
            name="ck_trace_retirement_work_state",
        ),
    )
    op.create_index("ix_trace_retirement_due", WORK, ["state", "available_at"])
    work_guard = (
        "OLD.state<>'completed' AND NEW.work_id=OLD.work_id "
        "AND NEW.scope_fingerprint=OLD.scope_fingerprint AND NEW.created_at=OLD.created_at "
        "AND NEW.updated_at>=OLD.updated_at AND NEW.retired_count>=OLD.retired_count "
        "AND NEW.removed_bytes>=OLD.removed_bytes AND NEW.skipped_count>=OLD.skipped_count "
        "AND (OLD.after_revision IS NULL OR (NEW.after_revision IS NOT NULL "
        "AND (NEW.after_revision>OLD.after_revision OR "
        "(NEW.after_revision=OLD.after_revision AND NEW.after_id>=OLD.after_id))))"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_trace_retirement_progress() RETURNS trigger "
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
                f"CREATE TRIGGER trace_retirement_progress_{suffix} BEFORE {operation} "
                f"ON {WORK} FOR EACH {level} EXECUTE FUNCTION aris_trace_retirement_progress()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER trace_retirement_progress_update BEFORE UPDATE ON {WORK} "
            f"WHEN NOT ({work_guard}) BEGIN SELECT "
            "RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER trace_retirement_progress_delete BEFORE DELETE ON {WORK} "
            "BEGIN SELECT RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
    op.create_table(
        TABLE,
        sa.Column("record_id", sa.String(36), sa.ForeignKey(ORIGINAL + ".id"), primary_key=True),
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
            "AND length(canonical_receipt)<=270336 AND length(canonical_tombstone)>0 "
            "AND length(canonical_tombstone)<=1024",
            name="ck_trace_retirement_documents",
        ),
    )
    original_guard(True)
    apply = (
        f"UPDATE {ORIGINAL} SET canonical_record=NEW.canonical_tombstone WHERE id=NEW.record_id;"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_trace_retirement_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'trace retirement is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for event in ("UPDATE OR DELETE", "TRUNCATE"):
            suffix = "rows" if event == "UPDATE OR DELETE" else "truncate"
            level = "ROW" if suffix == "rows" else "STATEMENT"
            op.execute(
                f"CREATE TRIGGER trace_retirement_{suffix} BEFORE {event} ON {TABLE} "
                f"FOR EACH {level} EXECUTE FUNCTION aris_trace_retirement_immutable()"
            )
        op.execute(
            "CREATE FUNCTION aris_trace_retirement_insert() "
            "RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN IF NOT EXISTS ({binding()}) THEN RAISE EXCEPTION "
            "'trace retirement source differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER trace_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_trace_retirement_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_trace_retirement_apply() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN {apply} IF NOT FOUND THEN RAISE EXCEPTION "
            "'trace body is unavailable' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER trace_retirement_apply AFTER INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_trace_retirement_apply()"
        )
    else:
        for event in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER trace_retirement_no_{event.lower()} "
                f"BEFORE {event} ON {TABLE} "
                "BEGIN SELECT RAISE(ABORT,'trace retirement is immutable'); END"
            )
        op.execute(
            f"CREATE TRIGGER trace_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) BEGIN SELECT "
            "RAISE(ABORT,'trace retirement source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER trace_retirement_apply AFTER INSERT ON {TABLE} BEGIN {apply} END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError("Expired trace bodies cannot be reconstructed; retain the new schema")
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(WORK)
    if pg():
        for name in ("insert", "apply", "immutable", "progress"):
            op.execute("DROP FUNCTION aris_trace_retirement_" + name + "()")
