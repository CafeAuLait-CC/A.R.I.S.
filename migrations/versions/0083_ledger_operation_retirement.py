"""Retire old operation bodies by reusing their already retained original success."""

import sqlalchemy as sa
from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None
TABLE = "usage_ledger_operation_retirements"
WORK = "usage_ledger_operation_retirement_work"
ORIGINAL = "usage_ledger_operations"


def pg():
    return op.get_bind().dialect.name == "postgresql"


def j(value, *path):
    if not path:
        return f"({value}::jsonb)" if pg() else f"json({value})"
    return (
        f"({value}::jsonb#>'{{{','.join(path)}}}')"
        if pg()
        else f"json_extract({value},'$.{'.'.join(path)}')"
    )


def t(value, *path):
    return f"({value}::jsonb#>>'{{{','.join(path)}}}')" if pg() else j(value, *path)


def same(a, b):
    return f"{a} IS NOT DISTINCT FROM {b}" if pg() else f"{a} IS {b}"


def instant(value):
    return f"({value})::timestamptz" if pg() else f"julianday({value})"


def obj(values):
    args = ",".join("'" + name + "'," + value for name, value in sorted(values.items()))
    return ("jsonb_build_object" if pg() else "json_object") + "(" + args + ")"


def original_guard(enabled):
    fixed = " AND ".join(
        same("NEW." + key, "OLD." + key)
        for key in ("id", "request_fingerprint", "result_fingerprint", "created_at")
    )
    allowed = (
        f"({fixed}) AND OLD.canonical_request<>'null' AND NEW.canonical_request='null' AND "
        f"EXISTS (SELECT 1 FROM {TABLE} r WHERE r.operation_id=OLD.id AND "
        f"NEW.canonical_result=r.canonical_tombstone)"
        if enabled
        else "false"
    )
    if pg():
        op.execute(f"DROP TRIGGER {ORIGINAL}_immutable ON {ORIGINAL}")
        if enabled:
            op.execute(
                "CREATE FUNCTION aris_ledger_operation_immutable() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
                + f"IF ({allowed}) THEN RETURN NEW; END IF; END IF; "
                + "RAISE EXCEPTION 'usage ledger history is immutable' USING "
                "ERRCODE='23000'; END $$"
            )
        function = "aris_ledger_operation_immutable" if enabled else "aris_usage_ledger_immutable"
        op.execute(
            f"CREATE TRIGGER {ORIGINAL}_immutable BEFORE UPDATE OR DELETE ON {ORIGINAL} "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    else:
        op.execute(f"DROP TRIGGER {ORIGINAL}_no_update")
        op.execute(
            f"CREATE TRIGGER {ORIGINAL}_no_update BEFORE UPDATE ON {ORIGINAL} WHEN NOT "
            f"({allowed}) BEGIN SELECT RAISE(ABORT,'usage ledger history is immutable'); "
            f"END"
        )


def binding():
    cap = "r.canonical_receipt"
    ledger = ("recording", "ledger")
    request = obj(
        {
            "operation": "'post_measurement'",
            "id": "o.id",
            "derivation_id": "r.derivation_id",
            "session_index": j(cap, "recording", "session_index"),
            "expected_result_fingerprint": t(cap, "recording", "derivation_result_fingerprint"),
            "expected_configuration_fingerprint": t(
                cap,
                "recording",
                "acceptance",
                "first_request",
                "expected_recording_configuration_fingerprint",
            ),
        }
    )
    marker = obj(
        {
            "assessment_scope": "'retired_ledger_operation'",
            "operation_id": "o.id",
            "retirement_fingerprint": "NEW.fingerprint",
        }
    )

    def size(value):
        return f"octet_length({value})" if pg() else f"length(CAST({value} AS BLOB))"

    conditions = [
        "o.id=NEW.operation_id",
        "r.derivation_id=NEW.derivation_id",
        "r.operation_id=o.id",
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
        "NEW.retired_at>=r.retired_at",
        "job.id=o.id",
        "job.state='completed'",
        "NEW.derivation_retirement_fingerprint=r.fingerprint",
        f"{t(cap, *ledger, 'id')}=o.id",
        f"{t(cap, *ledger, 'operation')}='post_measurement'",
        f"{t(cap, *ledger, 'request_fingerprint')}=o.request_fingerprint",
        f"{instant(t(cap, *ledger, 'created_at'))}={instant('o.created_at')}",
        same(j("o.canonical_result"), j(cap, *ledger)),
        same(j("o.canonical_request"), request),
        same(j("NEW.canonical_tombstone"), marker),
        f"NEW.original_request_bytes={size('o.canonical_request')}",
        f"NEW.original_result_bytes={size('o.canonical_result')}",
    ]
    return (
        f"SELECT 1 FROM {ORIGINAL} o JOIN usage_derivation_retirements r ON "
        f"r.operation_id=o.id JOIN usage_week_retention_work w ON w.id=r.work_id JOIN "
        f"usage_derivation_retirement_work previous ON previous.work_id=w.id JOIN {WORK} "
        f"progress ON progress.work_id=w.id JOIN usage_recording_jobs job ON job.id=o.id "
        f"WHERE " + " AND ".join(conditions)
    )


def immutable(table, prefix):
    if pg():
        op.execute(
            f"CREATE FUNCTION aris_{prefix}_immutable() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN RAISE EXCEPTION '{prefix} is immutable' USING ERRCODE='23000'; "
            f"END $$"
        )
        for event, level, suffix in (
            ("UPDATE OR DELETE", "ROW", "rows"),
            ("TRUNCATE", "STATEMENT", "truncate"),
        ):
            op.execute(
                f"CREATE TRIGGER {prefix}_{suffix} BEFORE {event} ON {table} FOR EACH "
                f"{level} EXECUTE FUNCTION aris_{prefix}_immutable()"
            )
    else:
        for event in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER {prefix}_no_{event.lower()} BEFORE {event} ON {table} "
                f"BEGIN SELECT RAISE(ABORT,'{prefix} is immutable'); END"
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
        *[
            sa.Column(name, sa.BigInteger(), nullable=False)
            for name in ("failures", "retired_count", "removed_bytes", "skipped_count")
        ],
        sa.Column("after_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("after_id", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.CheckConstraint(
            "state IN ('ready','waiting','completed','failed') AND failures>=0 AND "
            "failures<=3 AND retired_count>=0 AND removed_bytes>=0 AND skipped_count>=0 "
            "AND length(scope_fingerprint)=64 AND updated_at>=created_at AND ((after_as_of "
            "IS NULL AND after_id IS NULL) OR (after_as_of IS NOT NULL AND after_id IS NOT "
            "NULL)) AND ((state IN ('waiting','failed') AND reason IS NOT NULL) OR (state "
            "IN ('ready','completed') AND reason IS NULL)) AND ((state IN "
            "('ready','waiting') AND available_at IS NOT NULL) OR (state IN "
            "('completed','failed') AND available_at IS NULL))",
            name="ck_ledger_operation_retirement_work_state",
        ),
    )
    op.create_index("ix_ledger_operation_retirement_due", WORK, ["state", "available_at"])
    work_guard = (
        "OLD.state<>'completed' AND NEW.work_id=OLD.work_id AND "
        "NEW.scope_fingerprint=OLD.scope_fingerprint AND NEW.created_at=OLD.created_at AND "
        "NEW.updated_at>=OLD.updated_at AND NEW.retired_count>=OLD.retired_count AND "
        "NEW.removed_bytes>=OLD.removed_bytes AND NEW.skipped_count>=OLD.skipped_count AND "
        "(OLD.after_as_of IS NULL OR (NEW.after_as_of IS NOT NULL AND "
        "(NEW.after_as_of>OLD.after_as_of OR (NEW.after_as_of=OLD.after_as_of AND "
        "NEW.after_id>=OLD.after_id))))"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_ledger_operation_retirement_progress() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
            + f"IF ({work_guard}) THEN RETURN NEW; END IF; END IF; "
            + "RAISE EXCEPTION 'ledger operation maintenance input is immutable' USING "
            "ERRCODE='23000'; END $$"
        )
        for event, level, suffix in (
            ("UPDATE OR DELETE", "ROW", "rows"),
            ("TRUNCATE", "STATEMENT", "truncate"),
        ):
            op.execute(
                f"CREATE TRIGGER ledger_operation_retirement_progress_{suffix} BEFORE "
                f"{event} ON {WORK} FOR EACH {level} EXECUTE FUNCTION "
                f"aris_ledger_operation_retirement_progress()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER ledger_operation_retirement_progress_update BEFORE UPDATE ON "
            f"{WORK} WHEN NOT ({work_guard}) BEGIN SELECT RAISE(ABORT,'ledger operation "
            f"maintenance input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER ledger_operation_retirement_progress_delete BEFORE DELETE ON "
            f"{WORK} BEGIN SELECT RAISE(ABORT,'ledger operation maintenance input is "
            f"immutable'); END"
        )
    op.create_table(
        TABLE,
        sa.Column("operation_id", sa.String(36), sa.ForeignKey(ORIGINAL + ".id"), primary_key=True),
        sa.Column(
            "work_id", sa.String(36), sa.ForeignKey("usage_week_retention_work.id"), nullable=False
        ),
        sa.Column(
            "derivation_id",
            sa.String(36),
            sa.ForeignKey("usage_derivation_retirements.derivation_id"),
            unique=True,
            nullable=False,
        ),
        sa.Column("derivation_retirement_fingerprint", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("original_request_bytes", sa.BigInteger(), nullable=False),
        sa.Column("original_result_bytes", sa.BigInteger(), nullable=False),
        sa.Column("canonical_tombstone", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(derivation_retirement_fingerprint)=64 AND "
            "original_request_bytes>0 AND original_request_bytes<=65536 AND "
            "original_result_bytes>0 AND original_result_bytes<=65536 AND "
            "length(canonical_tombstone)>0 AND length(canonical_tombstone)<=1024",
            name="ck_ledger_operation_retirement_content",
        ),
    )
    original_guard(True)
    immutable(TABLE, "ledger_operation_retirement")
    apply = (
        f"UPDATE {ORIGINAL} SET canonical_request='null',"
        "canonical_result=NEW.canonical_tombstone WHERE id=NEW.operation_id;"
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_ledger_operation_retirement_insert() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF NOT EXISTS ("
            + binding()
            + ") THEN RAISE EXCEPTION 'ledger operation retirement source differs' USING "
            "ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER ledger_operation_retirement_insert BEFORE INSERT ON {TABLE} "
            f"FOR EACH ROW EXECUTE FUNCTION aris_ledger_operation_retirement_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_ledger_operation_retirement_apply() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN "
            + apply
            + (
                " IF NOT FOUND THEN RAISE EXCEPTION 'ledger operation body is unavailable' "
                "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
            )
        )
        op.execute(
            f"CREATE TRIGGER ledger_operation_retirement_apply AFTER INSERT ON {TABLE} FOR "
            f"EACH ROW EXECUTE FUNCTION aris_ledger_operation_retirement_apply()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER ledger_operation_retirement_insert BEFORE INSERT ON {TABLE} "
            f"WHEN NOT EXISTS ({binding()}) BEGIN SELECT RAISE(ABORT,'ledger operation "
            f"retirement source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER ledger_operation_retirement_apply AFTER INSERT ON {TABLE} "
            f"BEGIN {apply} END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError(
            "Retired ledger operation bodies require the new schema; use forward repair"
        )
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(WORK)
    if pg():
        for name in ("insert", "apply", "immutable", "progress"):
            op.execute("DROP FUNCTION aris_ledger_operation_retirement_" + name + "()")
        op.execute("DROP FUNCTION aris_ledger_operation_immutable()")
