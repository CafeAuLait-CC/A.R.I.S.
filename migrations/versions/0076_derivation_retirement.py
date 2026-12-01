"""Keep exact original success receipts while expiring checked old derivation bodies."""

import sqlalchemy as sa
from alembic import op

revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None
TABLE = "usage_derivation_retirements"
WORK = "usage_derivation_retirement_work"
ORIGINAL = "usage_derivations"
META = (
    "id",
    "event_id",
    "agent_id",
    "node_id",
    "source_count",
    "identity_revision",
    "as_of",
    "created_at",
    "request_fingerprint",
    "result_fingerprint",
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
    request = (
        "json_extract_path_text(OLD.canonical_result::json,'request')"
        if pg()
        else t("OLD.canonical_result", "request")
    )
    equal = " AND ".join(same("NEW." + key, "OLD." + key) for key in (*META, "canonical_result"))
    copy = (
        f"({equal}) AND ((NOT OLD.input_in_result AND NEW.input_in_result "
        "AND NEW.canonical_request='null') OR (OLD.input_in_result AND NOT NEW.input_in_result "
        f"AND NEW.canonical_request={request}))"
    )
    allowed = copy
    if retirement:
        fixed = " AND ".join(same("NEW." + key, "OLD." + key) for key in META)
        allowed += (
            f" OR (({fixed}) AND NEW.input_in_result AND NEW.canonical_request='null' "
            f"AND EXISTS (SELECT 1 FROM {TABLE} r WHERE r.derivation_id=OLD.id "
            "AND r.node_id=OLD.node_id AND NEW.canonical_result=r.canonical_tombstone "
            "AND OLD.canonical_result<>r.canonical_tombstone))"
        )
    if pg():
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_usage_derivation_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
            f"IF ({allowed}) THEN RETURN NEW; END IF; END IF; "
            "RAISE EXCEPTION 'usage derivation is immutable' USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER usage_derivation_no_update")
        op.execute(
            f"CREATE TRIGGER usage_derivation_no_update BEFORE UPDATE ON {ORIGINAL} "
            f"WHEN NOT ({allowed}) BEGIN SELECT RAISE(ABORT,'usage derivation is immutable'); END"
        )


def binding():
    cap = "NEW.canonical_receipt"
    conditions = [
        "d.id=NEW.derivation_id",
        "d.node_id=NEW.node_id",
        "w.id=NEW.work_id",
        "w.state='completed'",
        "w.stage='done'",
        "progress.work_id=w.id",
        "progress.state IN ('ready','waiting')",
        "progress.available_at<=NEW.retired_at",
        "l.operation_id=NEW.operation_id",
        "a.key=l.window_key",
        "a.node_id=d.node_id",
        "e.id=l.entry_id",
        "e.node_id=d.node_id",
        "job.state='completed'",
        "job.id=o.id",
        "o.id=l.operation_id",
        f"{t('o.canonical_request', 'derivation_id')}=d.id",
        f"{t('w.canonical_request', 'source', 'node_id')}=d.node_id",
        f"{t('w.canonical_request', 'source', 'agent_id')}=d.agent_id",
        f"{t(cap, 'assessment_scope')}='retired_derivation_artifact'",
        f"{t(cap, 'work_id')}=w.id",
        f"{t(cap, 'work_fingerprint')}=w.fingerprint",
        f"{t(cap, 'week')}=CAST(w.week AS TEXT)",
        f"{t(cap, 'fingerprint')}=NEW.fingerprint",
        f"{t(cap, 'provenance', 'fingerprint')}=NEW.provenance_fingerprint",
        f"{t(cap, 'provenance', 'receipt', 'id')}=d.id",
        f"{t(cap, 'provenance', 'receipt', 'event_id')}=d.event_id",
        f"{t(cap, 'provenance', 'node_id')}=d.node_id",
        f"{t(cap, 'provenance', 'agent_id')}=d.agent_id",
        f"{t(cap, 'provenance', 'receipt', 'request_fingerprint')}=d.request_fingerprint",
        f"{t(cap, 'provenance', 'receipt', 'result_fingerprint')}=d.result_fingerprint",
        f"CAST({t(cap, 'provenance', 'receipt', 'source_count')} AS BIGINT)=d.source_count",
        f"CAST({t(cap, 'provenance', 'identity_revision')} AS BIGINT)=d.identity_revision",
        f"{instant(t(cap, 'provenance', 'as_of'))}={instant('d.as_of')}",
        f"{instant(t(cap, 'provenance', 'receipt', 'created_at'))}={instant('d.created_at')}",
        f"{instant(t(cap, 'retired_at'))}={instant('NEW.retired_at')}",
        "NEW.retired_at>=d.created_at",
        "NEW.retired_at>=w.updated_at",
        "d.created_at<=w.updated_at",
        f"{t(cap, 'recording', 'request', 'key')}=a.key",
        f"{t(cap, 'recording', 'request', 'expected_acceptance_fingerprint')}=a.fingerprint",
        f"{t(cap, 'recording', 'derivation_result_fingerprint')}=d.result_fingerprint",
        same(
            j(cap, "recording", "ledger"),
            "o.canonical_result::jsonb" if pg() else "json(o.canonical_result)",
        ),
        f"{t(cap, 'entry_fingerprint')}=e.fingerprint",
        f"{t('NEW.canonical_tombstone', 'assessment_scope')}='retired_derivation_artifact'",
        f"{t('NEW.canonical_tombstone', 'derivation_id')}=d.id",
        f"{t('NEW.canonical_tombstone', 'retirement_id')}=NEW.id",
        f"{t('NEW.canonical_tombstone', 'provenance_fingerprint')}=NEW.provenance_fingerprint",
        f"{t('d.canonical_result', 'request', 'id')}=d.id",
        "(SELECT count(*) FROM usage_day_detail_retirements days WHERE days.work_id=w.id)>=7",
        "EXISTS (SELECT 1 FROM usage_stable_window_acceptances newer "
        "JOIN usage_stable_recording_links nl ON nl.window_key=newer.key "
        "JOIN usage_ledger_entries ne ON ne.id=nl.entry_id "
        "WHERE newer.run_id=a.run_id AND newer.node_id=a.node_id "
        "AND ne.end_at>e.end_at)",
    ]
    length = "octet_length" if pg() else "length"
    req = "d.canonical_request" if pg() else "CAST(d.canonical_request AS BLOB)"
    res = "d.canonical_result" if pg() else "CAST(d.canonical_result AS BLOB)"
    conditions.append(
        f"CAST({t(cap, 'original_canonical_bytes')} AS BIGINT)={length}({req})+{length}({res})"
    )
    return (
        f"SELECT 1 FROM {ORIGINAL} d JOIN usage_week_retention_work w ON w.id=NEW.work_id "
        f"JOIN {WORK} progress ON progress.work_id=w.id "
        "JOIN usage_stable_recording_links l ON l.operation_id=NEW.operation_id "
        "JOIN usage_stable_window_acceptances a ON a.key=l.window_key "
        "JOIN usage_ledger_entries e ON e.id=l.entry_id "
        "JOIN usage_ledger_operations o ON o.id=l.operation_id "
        "JOIN usage_recording_jobs job ON job.id=o.id WHERE " + " AND ".join(conditions)
    )


def upgrade():
    op.create_index(
        "ix_stable_acceptance_run", "usage_stable_window_acceptances", ["node_id", "run_id"]
    )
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
        sa.Column("after_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("after_id", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.CheckConstraint(
            "state IN ('ready','waiting','completed','failed') AND failures>=0 AND failures<=3 "
            "AND retired_count>=0 AND removed_bytes>=0 AND skipped_count>=0 "
            "AND length(scope_fingerprint)=64 AND updated_at>=created_at "
            "AND ((after_as_of IS NULL AND after_id IS NULL) OR "
            "(after_as_of IS NOT NULL AND after_id IS NOT NULL)) "
            "AND ((state IN ('waiting','failed') AND reason IS NOT NULL) OR "
            "(state IN ('ready','completed') AND reason IS NULL)) "
            "AND ((state IN ('ready','waiting') AND available_at IS NOT NULL) OR "
            "(state IN ('completed','failed') AND available_at IS NULL))",
            name="ck_derivation_retirement_work_state",
        ),
    )
    op.create_index("ix_derivation_retirement_due", WORK, ["state", "available_at"])
    work_guard = (
        "OLD.state<>'completed' AND NEW.work_id=OLD.work_id "
        "AND NEW.scope_fingerprint=OLD.scope_fingerprint AND NEW.created_at=OLD.created_at "
        "AND NEW.updated_at>=OLD.updated_at AND NEW.retired_count>=OLD.retired_count "
        "AND NEW.removed_bytes>=OLD.removed_bytes AND NEW.skipped_count>=OLD.skipped_count "
        "AND (OLD.after_as_of IS NULL OR (NEW.after_as_of IS NOT NULL "
        "AND (NEW.after_as_of>OLD.after_as_of OR "
        "(NEW.after_as_of=OLD.after_as_of AND NEW.after_id>=OLD.after_id))))"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_derivation_retirement_progress() RETURNS trigger "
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
                f"CREATE TRIGGER derivation_retirement_progress_{suffix} BEFORE {operation} "
                f"ON {WORK} FOR EACH {level} EXECUTE FUNCTION aris_derivation_retirement_progress()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER derivation_retirement_progress_update BEFORE UPDATE ON {WORK} "
            f"WHEN NOT ({work_guard}) BEGIN SELECT "
            "RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER derivation_retirement_progress_delete BEFORE DELETE ON {WORK} "
            "BEGIN SELECT RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
    op.create_table(
        TABLE,
        sa.Column(
            "derivation_id", sa.String(36), sa.ForeignKey(ORIGINAL + ".id"), primary_key=True
        ),
        sa.Column("id", sa.String(36), nullable=False, unique=True),
        sa.Column(
            "work_id", sa.String(36), sa.ForeignKey("usage_week_retention_work.id"), nullable=False
        ),
        sa.Column(
            "operation_id",
            sa.String(36),
            sa.ForeignKey("usage_stable_recording_links.operation_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("provenance_fingerprint", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_receipt", sa.Text(), nullable=False),
        sa.Column("canonical_tombstone", sa.Text(), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(provenance_fingerprint)=64 "
            "AND length(canonical_receipt)>0 AND length(canonical_receipt)<=12288 "
            "AND length(canonical_tombstone)>0 AND length(canonical_tombstone)<=1024",
            name="ck_derivation_retirement_documents",
        ),
    )
    original_guard(True)
    apply = (
        f"UPDATE {ORIGINAL} SET canonical_result=NEW.canonical_tombstone,"
        "canonical_request='null',input_in_result=true WHERE id=NEW.derivation_id;"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_derivation_retirement_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'derivation retirement is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for event in ("UPDATE OR DELETE", "TRUNCATE"):
            suffix = "rows" if event == "UPDATE OR DELETE" else "truncate"
            level = "ROW" if suffix == "rows" else "STATEMENT"
            op.execute(
                f"CREATE TRIGGER derivation_retirement_{suffix} BEFORE {event} ON {TABLE} "
                f"FOR EACH {level} EXECUTE FUNCTION aris_derivation_retirement_immutable()"
            )
        op.execute(
            "CREATE FUNCTION aris_derivation_retirement_insert() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN IF NOT EXISTS ({binding()}) THEN RAISE EXCEPTION "
            "'derivation retirement source differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER derivation_retirement_insert BEFORE INSERT ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_derivation_retirement_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_derivation_retirement_apply() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN {apply} IF NOT FOUND THEN RAISE EXCEPTION "
            "'derivation body is unavailable' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER derivation_retirement_apply AFTER INSERT ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_derivation_retirement_apply()"
        )
    else:
        for event in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER derivation_retirement_no_{event.lower()} BEFORE {event} "
                f"ON {TABLE} BEGIN SELECT RAISE(ABORT,'derivation retirement is immutable'); END"
            )
        op.execute(
            f"CREATE TRIGGER derivation_retirement_insert BEFORE INSERT ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) BEGIN SELECT "
            "RAISE(ABORT,'derivation retirement source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER derivation_retirement_apply AFTER INSERT ON {TABLE} BEGIN {apply} END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError(
            "Expired derivation bodies cannot be reconstructed; retain the new schema"
        )
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(WORK)
    op.drop_index("ix_stable_acceptance_run", table_name="usage_stable_window_acceptances")
    if pg():
        for name in ("insert", "apply", "immutable"):
            op.execute("DROP FUNCTION aris_derivation_retirement_" + name + "()")
        op.execute("DROP FUNCTION aris_derivation_retirement_progress()")
