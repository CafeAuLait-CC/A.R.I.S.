"""Replace expired stable acceptance bodies with links to existing original-success receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None
TABLE = "usage_acceptance_retirements"
WORK = "usage_acceptance_retirement_work"
ORIGINAL = "usage_stable_window_acceptances"
META = (
    "key",
    "layout_key",
    "node_id",
    "run_id",
    "configuration_fingerprint",
    "identity_revision",
    "event_id",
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
        (
            f"({fixed}) AND EXISTS (SELECT 1 FROM {TABLE} r WHERE r.key=OLD.key "
            "AND NEW.canonical_record=r.canonical_tombstone "
            "AND OLD.canonical_record<>r.canonical_tombstone)"
        )
        if retirement
        else "false"
    )
    if pg():
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_stable_acceptance_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
            f"IF ({allowed}) THEN RETURN NEW; END IF; END IF; "
            "RAISE EXCEPTION 'stable window evidence is immutable' USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER stable_acceptance_no_update")
        op.execute(
            f"CREATE TRIGGER stable_acceptance_no_update BEFORE UPDATE ON {ORIGINAL} "
            f"WHEN NOT ({allowed}) BEGIN SELECT "
            "RAISE(ABORT,'stable window evidence is immutable'); END"
        )


def binding():
    cap = "NEW.canonical_receipt"
    old = "r.canonical_receipt"
    accepted = ("recording", "acceptance")
    conditions = [
        "a.key=NEW.key",
        "r.derivation_id=NEW.derivation_id",
        "r.work_id=NEW.work_id",
        "w.id=r.work_id",
        "w.state='completed'",
        "w.stage='done'",
        "previous.work_id=w.id",
        "previous.state='completed'",
        "progress.work_id=w.id",
        "progress.state IN ('ready','waiting')",
        "progress.scope_fingerprint=previous.scope_fingerprint",
        "progress.available_at<=NEW.retired_at",
        "l.operation_id=r.operation_id",
        "l.window_key=a.key",
        "job.id=r.operation_id",
        "job.state='completed'",
        "a.node_id=r.node_id",
        "a.created_at<=w.updated_at",
        "NEW.retired_at>=r.retired_at",
        f"{t(old, *accepted, 'key')}=a.key",
        f"{t(old, *accepted, 'fingerprint')}=a.fingerprint",
        f"{t(old, *accepted, 'event_id')}=a.event_id",
        f"{instant(t(old, *accepted, 'created_at'))}={instant('a.created_at')}",
        f"{t(old, *accepted, 'first_request', 'expected_recording_configuration_fingerprint')}"
        "=a.configuration_fingerprint",
        f"CAST({t(old, *accepted, 'first_request', 'identity_revision')} AS BIGINT)"
        "=a.identity_revision",
        f"{t(old, *accepted, 'first_request', 'window', 'reference', 'run_id')}=a.run_id",
        f"{t('a.canonical_record', 'fingerprint')}=a.fingerprint",
        f"{t('a.canonical_record', 'event_id')}=a.event_id",
        f"{t('a.canonical_record', 'proof', 'layout_key')}=a.layout_key",
        same(j("a.canonical_record", "request"), j(old, *accepted, "first_request")),
        f"{t('a.canonical_record', 'proof', 'fingerprint')}="
        f"{t(old, *accepted, 'proof_fingerprint')}",
        f"{t(cap, 'assessment_scope')}='retired_stable_acceptance'",
        f"{t(cap, 'key')}=a.key",
        f"{t(cap, 'layout_key')}=a.layout_key",
        f"{t(cap, 'work_id')}=w.id",
        f"{t(cap, 'derivation_id')}=r.derivation_id",
        f"{t(cap, 'derivation_retirement_id')}=r.id",
        f"{t(cap, 'derivation_retirement_fingerprint')}=r.fingerprint",
        f"{t(cap, 'fingerprint')}=NEW.fingerprint",
        f"{instant(t(cap, 'retired_at'))}={instant('NEW.retired_at')}",
        f"{t('NEW.canonical_tombstone', 'assessment_scope')}='retired_stable_acceptance'",
        f"{t('NEW.canonical_tombstone', 'key')}=a.key",
        f"{t('NEW.canonical_tombstone', 'retirement_id')}=NEW.id",
        f"{t('NEW.canonical_tombstone', 'derivation_retirement_fingerprint')}=r.fingerprint",
    ]
    size = (
        "octet_length(a.canonical_record)" if pg() else "length(CAST(a.canonical_record AS BLOB))"
    )
    conditions.append(f"CAST({t(cap, 'original_canonical_bytes')} AS BIGINT)={size}")
    return (
        f"SELECT 1 FROM {ORIGINAL} a JOIN usage_derivation_retirements r "
        "ON r.derivation_id=NEW.derivation_id "
        "JOIN usage_week_retention_work w ON w.id=r.work_id "
        "JOIN usage_derivation_retirement_work previous ON previous.work_id=w.id "
        f"JOIN {WORK} progress ON progress.work_id=w.id "
        "JOIN usage_stable_recording_links l ON l.operation_id=r.operation_id "
        "JOIN usage_recording_jobs job ON job.id=r.operation_id WHERE " + " AND ".join(conditions)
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
        sa.Column("after_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("after_id", sa.String(64), nullable=True),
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
            name="ck_acceptance_retirement_work_state",
        ),
    )
    op.create_index("ix_acceptance_retirement_due", WORK, ["state", "available_at"])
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
            "CREATE FUNCTION aris_acceptance_retirement_progress() RETURNS trigger "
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
                f"CREATE TRIGGER acceptance_retirement_progress_{suffix} BEFORE {operation} "
                f"ON {WORK} FOR EACH {level} EXECUTE FUNCTION aris_acceptance_retirement_progress()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER acceptance_retirement_progress_update BEFORE UPDATE ON {WORK} "
            f"WHEN NOT ({work_guard}) BEGIN SELECT "
            "RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER acceptance_retirement_progress_delete BEFORE DELETE ON {WORK} "
            "BEGIN SELECT RAISE(ABORT,'derivation maintenance input is immutable'); END"
        )
    op.create_table(
        TABLE,
        sa.Column("key", sa.String(64), sa.ForeignKey(ORIGINAL + ".key"), primary_key=True),
        sa.Column("id", sa.String(36), nullable=False, unique=True),
        sa.Column(
            "work_id", sa.String(36), sa.ForeignKey("usage_week_retention_work.id"), nullable=False
        ),
        sa.Column(
            "derivation_id",
            sa.String(36),
            sa.ForeignKey("usage_derivation_retirements.derivation_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_receipt", sa.Text(), nullable=False),
        sa.Column("canonical_tombstone", sa.Text(), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_receipt)>0 "
            "AND length(canonical_receipt)<=2048 AND length(canonical_tombstone)>0 "
            "AND length(canonical_tombstone)<=1024",
            name="ck_acceptance_retirement_documents",
        ),
    )
    original_guard(True)
    apply = f"UPDATE {ORIGINAL} SET canonical_record=NEW.canonical_tombstone WHERE key=NEW.key;"
    if pg():
        op.execute(
            "CREATE FUNCTION aris_acceptance_retirement_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'acceptance retirement is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        for event in ("UPDATE OR DELETE", "TRUNCATE"):
            suffix = "rows" if event == "UPDATE OR DELETE" else "truncate"
            level = "ROW" if suffix == "rows" else "STATEMENT"
            op.execute(
                f"CREATE TRIGGER acceptance_retirement_{suffix} BEFORE {event} ON {TABLE} "
                f"FOR EACH {level} EXECUTE FUNCTION aris_acceptance_retirement_immutable()"
            )
        op.execute(
            "CREATE FUNCTION aris_acceptance_retirement_insert() "
            "RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN IF NOT EXISTS ({binding()}) THEN RAISE EXCEPTION "
            "'acceptance retirement source differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER acceptance_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_acceptance_retirement_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_acceptance_retirement_apply() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN {apply} IF NOT FOUND THEN RAISE EXCEPTION "
            "'acceptance body is unavailable' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER acceptance_retirement_apply AFTER INSERT "
            f"ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_acceptance_retirement_apply()"
        )
    else:
        for event in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER acceptance_retirement_no_{event.lower()} "
                f"BEFORE {event} ON {TABLE} "
                "BEGIN SELECT RAISE(ABORT,'acceptance retirement is immutable'); END"
            )
        op.execute(
            f"CREATE TRIGGER acceptance_retirement_insert BEFORE INSERT "
            f"ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) BEGIN SELECT "
            "RAISE(ABORT,'acceptance retirement source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER acceptance_retirement_apply AFTER INSERT ON {TABLE} BEGIN {apply} END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError(
            "Expired acceptance bodies cannot be reconstructed; retain the new schema"
        )
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(WORK)
    if pg():
        for name in ("insert", "apply", "immutable", "progress"):
            op.execute("DROP FUNCTION aris_acceptance_retirement_" + name + "()")
