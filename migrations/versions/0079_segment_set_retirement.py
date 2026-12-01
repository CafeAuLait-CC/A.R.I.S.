"""Retire old segment analyses after their original verified trace body exit."""

import sqlalchemy as sa
from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None
TABLE = "usage_segment_set_retirements"
WORK = "usage_segment_set_retirement_work"
ORIGINAL = "usage_residency_segment_sets"
META = (
    "id",
    "event_id",
    "attestation_id",
    "consumer_id",
    "segment_count",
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
        f"({fixed}) AND EXISTS (SELECT 1 FROM {TABLE} r WHERE r.set_id=OLD.id "
        "AND NEW.canonical_record=r.canonical_tombstone "
        "AND OLD.canonical_record<>r.canonical_tombstone)"
        if retirement
        else "false"
    )
    if pg():
        op.execute(f"DROP TRIGGER usage_residency_segment_sets_immutable ON {ORIGINAL}")
        if retirement:
            op.execute(
                "CREATE FUNCTION aris_retirable_residency_set_guard() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
                + f"IF ({allowed}) THEN RETURN NEW; END IF; END IF; "
                + "RAISE EXCEPTION 'residency segment history is immutable' "
                "USING ERRCODE='23000'; END $$"
            )
            function = "aris_retirable_residency_set_guard"
        else:
            function = "aris_residency_segments_immutable"
        op.execute(
            "CREATE TRIGGER usage_residency_segment_sets_immutable BEFORE UPDATE OR DELETE "
            f"ON {ORIGINAL} FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
        if not retirement:
            op.execute("DROP FUNCTION aris_retirable_residency_set_guard()")
    else:
        op.execute("DROP TRIGGER usage_residency_segment_sets_no_update")
        op.execute(
            f"CREATE TRIGGER usage_residency_segment_sets_no_update BEFORE UPDATE ON {ORIGINAL} "
            f"WHEN NOT ({allowed}) BEGIN SELECT "
            "RAISE(ABORT,'residency segment history is immutable'); END"
        )


def arrlen(value):
    return f"jsonb_array_length({value})" if pg() else f"json_array_length({value})"


def binding():
    cap = "NEW.canonical_receipt"
    p = ("provenance",)
    raw = "a.canonical_record"
    conditions = [
        "a.id=NEW.set_id",
        "a.attestation_id=t.id",
        "t.record_id=x.record_id",
        "x.id=NEW.trace_retirement_id",
        "x.work_id=NEW.work_id",
        "x.work_id=w.id",
        "w.state='completed'",
        "w.stage='done'",
        "previous.work_id=w.id",
        "previous.state='completed'",
        "progress.work_id=w.id",
        "progress.state IN ('ready','waiting')",
        "progress.available_at<=NEW.retired_at",
        "NEW.retired_at>=x.retired_at",
        "NEW.retired_at>=a.created_at",
        f"{t(cap, 'assessment_scope')}='retired_residency_segment_set'",
        f"{t(cap, 'work_id')}=NEW.work_id",
        f"{t(cap, 'trace_retirement_id')}=x.id",
        f"{t(cap, 'trace_retirement_fingerprint')}=x.fingerprint",
        f"{t(cap, 'fingerprint')}=NEW.fingerprint",
        f"{instant(t(cap, 'retired_at'))}={instant('NEW.retired_at')}",
        f"{t(cap, *p, 'assessment_scope')}='retained_segment_set_provenance'",
        same(j(cap, *p, "request"), j(raw, "request")),
        f"{t(cap, *p, 'request', 'id')}=a.id",
        f"{t(cap, *p, 'event_id')}=a.event_id",
        f"{t(cap, *p, 'consumer_id')}=a.consumer_id",
        f"{t(cap, *p, 'consumer_id')}=t.consumer_id",
        f"{t(cap, *p, 'source_record_id')}=t.record_id",
        f"{t(cap, *p, 'request', 'source', 'attestation_id')}=t.id",
        f"{t(cap, *p, 'request', 'source', 'expected_attestation_fingerprint')}=t.fingerprint",
        f"{t(raw, 'analysis', 'attestation', 'fingerprint')}=t.fingerprint",
        f"{t(raw, 'analysis', 'attestation', 'request', 'record_id')}=x.record_id",
        f"{t(cap, *p, 'configuration_fingerprint')}="
        f"{t('t.canonical_record', 'configuration_fingerprint')}",
        f"CAST({t(cap, *p, 'source_revision')} AS BIGINT)=t.revision",
        f"CAST({t(cap, *p, 'source_first_seq')} AS BIGINT)=t.first_seq",
        f"CAST({t(cap, *p, 'source_last_seq')} AS BIGINT)=t.last_seq",
        f"CAST({t(cap, *p, 'segment_count')} AS BIGINT)=a.segment_count",
        f"a.segment_count={arrlen(j(raw, 'analysis', 'segments'))}",
        f"{t(cap, *p, 'analysis_fingerprint')}={t(raw, 'analysis', 'fingerprint')}",
        f"{t(cap, *p, 'original_fingerprint')}=a.fingerprint",
        f"{t(raw, 'fingerprint')}=a.fingerprint",
        f"{instant(t(cap, *p, 'analyzed_at'))}={instant(t(raw, 'analysis', 'read_at'))}",
        f"{instant(t(cap, *p, 'created_at'))}={instant('a.created_at')}",
        f"{t('NEW.canonical_tombstone', 'assessment_scope')}='retired_residency_segment_set'",
        f"{t('NEW.canonical_tombstone', 'set_id')}=a.id",
        f"{t('NEW.canonical_tombstone', 'retirement_id')}=NEW.id",
        f"{t('NEW.canonical_tombstone', 'provenance_fingerprint')}={t(cap, *p, 'fingerprint')}",
    ]
    size = (
        "octet_length(a.canonical_record)" if pg() else "length(CAST(a.canonical_record AS BLOB))"
    )
    conditions.append(f"CAST({t(cap, 'original_canonical_bytes')} AS BIGINT)={size}")
    return (
        f"SELECT 1 FROM {ORIGINAL} a JOIN usage_trace_attestations t ON t.id=a.attestation_id "
        "JOIN usage_trace_retirements x ON x.record_id=t.record_id "
        "JOIN usage_week_retention_work w ON w.id=x.work_id "
        "JOIN usage_trace_retirement_work previous ON previous.work_id=w.id "
        f"JOIN {WORK} progress ON progress.work_id=w.id WHERE " + " AND ".join(conditions)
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
            name="ck_segment_set_retirement_work_state",
        ),
    )
    op.create_index("ix_segment_set_retirement_due", WORK, ["state", "available_at"])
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
            "CREATE FUNCTION aris_segment_set_retirement_progress() RETURNS trigger "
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
                f"CREATE TRIGGER segment_set_retirement_progress_{suffix} BEFORE {operation} "
                f"ON {WORK} FOR EACH {level} "
                "EXECUTE FUNCTION aris_segment_set_retirement_progress()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER segment_set_retirement_progress_update BEFORE UPDATE ON {WORK} "
            f"WHEN NOT ({work_guard}) BEGIN SELECT "
            "RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER segment_set_retirement_progress_delete BEFORE DELETE ON {WORK} "
            "BEGIN SELECT RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
    op.create_table(
        TABLE,
        sa.Column("set_id", sa.String(36), sa.ForeignKey(ORIGINAL + ".id"), primary_key=True),
        sa.Column(
            "trace_retirement_id",
            sa.String(36),
            sa.ForeignKey("usage_trace_retirements.id"),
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
            "AND length(canonical_receipt)<=8192 AND length(canonical_tombstone)>0 "
            "AND length(canonical_tombstone)<=1024",
            name="ck_segment_set_retirement_documents",
        ),
    )
    original_guard(True)
    apply = f"UPDATE {ORIGINAL} SET canonical_record=NEW.canonical_tombstone WHERE id=NEW.set_id;"
    if pg():
        op.execute(
            "CREATE FUNCTION aris_segment_set_retirement_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'segment set retirement is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for event in ("UPDATE OR DELETE", "TRUNCATE"):
            suffix = "rows" if event == "UPDATE OR DELETE" else "truncate"
            level = "ROW" if suffix == "rows" else "STATEMENT"
            op.execute(
                f"CREATE TRIGGER segment_set_retirement_{suffix} BEFORE {event} ON {TABLE} "
                f"FOR EACH {level} EXECUTE FUNCTION aris_segment_set_retirement_immutable()"
            )
        op.execute(
            "CREATE FUNCTION aris_segment_set_retirement_insert() "
            "RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN IF NOT EXISTS ({binding()}) THEN RAISE EXCEPTION "
            "'segment set retirement source differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER segment_set_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_segment_set_retirement_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_segment_set_retirement_apply() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN {apply} IF NOT FOUND THEN RAISE EXCEPTION "
            "'segment body is unavailable' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER segment_set_retirement_apply AFTER INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_segment_set_retirement_apply()"
        )
    else:
        for event in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER segment_set_retirement_no_{event.lower()} "
                f"BEFORE {event} ON {TABLE} "
                "BEGIN SELECT RAISE(ABORT,'segment set retirement is immutable'); END"
            )
        op.execute(
            f"CREATE TRIGGER segment_set_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) BEGIN SELECT "
            "RAISE(ABORT,'segment set retirement source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER segment_set_retirement_apply AFTER INSERT ON {TABLE} BEGIN {apply} END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError("Expired segment bodies cannot be reconstructed; retain the new schema")
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(WORK)
    if pg():
        for name in ("insert", "apply", "immutable", "progress"):
            op.execute("DROP FUNCTION aris_segment_set_retirement_" + name + "()")
