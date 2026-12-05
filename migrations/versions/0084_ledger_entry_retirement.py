"""Retire exact old measurement bodies while preserving original chain IDs and references."""

import sqlalchemy as sa
from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None
TABLE = "usage_ledger_entry_retirements"
WORK = "usage_ledger_entry_retirement_work"
CONFIG = "usage_ledger_posting_configurations"
ORIGINAL = "usage_ledger_entries"


def original_guard(enabled):
    fixed = " AND ".join(
        same("NEW." + key, "OLD." + key)
        for key in (
            "id",
            "event_id",
            "node_id",
            "gpu_uuid",
            "owner_id",
            "revision",
            "kind",
            "measurement_key",
            "target_id",
            "target_kind",
            "start_at",
            "end_at",
            "observed_microseconds",
            "recorded_at",
            "previous_fingerprint",
            "fingerprint",
        )
    )
    allowed = (
        f"({fixed}) AND OLD.kind='measurement' AND EXISTS (SELECT 1 FROM {TABLE} r "
        "WHERE r.entry_id=OLD.id AND NEW.canonical_entry=r.canonical_tombstone "
        "AND OLD.canonical_entry<>r.canonical_tombstone)"
        if enabled
        else "false"
    )
    if pg():
        op.execute(f"DROP TRIGGER {ORIGINAL}_immutable ON {ORIGINAL}")
        if enabled:
            op.execute(
                "CREATE FUNCTION aris_ledger_entry_immutable() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN IF TG_OP='UPDATE' THEN "
                + f"IF ({allowed}) THEN RETURN NEW; END IF; END IF; "
                + "RAISE EXCEPTION 'usage ledger history is immutable' USING "
                "ERRCODE='23000'; END $$"
            )
        function = "aris_ledger_entry_immutable" if enabled else "aris_usage_ledger_immutable"
        op.execute(
            f"CREATE TRIGGER {ORIGINAL}_immutable BEFORE UPDATE OR DELETE ON {ORIGINAL} "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    else:
        op.execute(f"DROP TRIGGER {ORIGINAL}_no_update")
        op.execute(
            f"CREATE TRIGGER {ORIGINAL}_no_update BEFORE UPDATE ON {ORIGINAL} WHEN NOT "
            f"({allowed}) BEGIN SELECT RAISE(ABORT,'usage ledger history is immutable'); END"
        )


def binding():
    cap, original = "r.canonical_receipt", "e.canonical_entry"
    measurement = ("details", "measurement")
    expected_config = t(
        cap,
        "recording",
        "acceptance",
        "first_request",
        "expected_recording_configuration_fingerprint",
    )
    point = (
        "(s.canonical_segment::jsonb->'entries'->((e.revision-s.first_revision)::integer))"
        if pg()
        else "json_extract(s.canonical_segment,'$.entries['||(e.revision-s.first_revision)||']')"
    )
    expected = obj(
        {
            "entry_id": "e.id",
            "revision": "e.revision",
            "fingerprint": "e.fingerprint",
            "previous_fingerprint": "e.previous_fingerprint",
            "recorded_at": j(original, "recorded_at"),
            "kind": "'measurement'",
            "gpu_uuid": "e.gpu_uuid",
            "owner_id": "e.owner_id",
            "model": t(original, *measurement, "model"),
            "start_at": j(original, *measurement, "start_at"),
            "end_at": j(original, *measurement, "end_at"),
            "timing_fingerprint": t(original, *measurement, "timing_fingerprint"),
            "window_fingerprint": "e.measurement_key",
            "source_derivation_id": "r.derivation_id",
            "target_id": "NULL",
            "target_fingerprint": "NULL",
        }
    )
    without_config = (
        f"({point}-'posting_configuration_fingerprint')"
        if pg()
        else f"json_remove({point},'$.posting_configuration_fingerprint')"
    )
    marker = obj(
        {
            "assessment_scope": "'retired_ledger_measurement'",
            "entry_id": "e.id",
            "retirement_fingerprint": "NEW.fingerprint",
        }
    )
    size = f"octet_length({original})" if pg() else f"length(CAST({original} AS BLOB))"
    conditions = [
        "e.id=NEW.entry_id",
        "e.kind='measurement'",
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
        "job.state='completed'",
        "progress.available_at<=NEW.retired_at",
        "NEW.retired_at>=r.retired_at",
        "NEW.derivation_retirement_fingerprint=r.fingerprint",
        "s.id=NEW.segment_id",
        "s.node_id=e.node_id",
        "s.fingerprint=NEW.segment_fingerprint",
        "e.revision BETWEEN s.first_revision AND s.last_revision",
        "c.fingerprint=NEW.posting_configuration_fingerprint",
        f"{t(cap, 'entry_fingerprint')}=e.fingerprint",
        f"{t(cap, 'recording', 'ledger', 'effect')}='recorded'",
        f"{t(cap, 'recording', 'ledger', 'entries', '0')}=e.id",
        f"{t(cap, 'recording', 'ledger', 'entry_fingerprints', '0')}=e.fingerprint",
        f"{t(cap, 'recording', 'ledger', 'head', 'node_id')}=e.node_id",
        f"CAST({t(cap, 'recording', 'ledger', 'head', 'revision')} AS TEXT)="
        "CAST(e.revision AS TEXT)",
        f"{t(cap, 'recording', 'ledger', 'head', 'fingerprint')}=e.fingerprint",
        f"{instant(t(cap, 'recording', 'ledger', 'created_at'))}={instant('e.recorded_at')}",
        f"{expected_config}=c.fingerprint",
        f"{t(original, *measurement, 'source_derivation_id')}=r.derivation_id",
        same(
            j(original, *measurement, "source_session_index"), j(cap, "recording", "session_index")
        ),
        same(
            j(original, *measurement, "identity_revision"),
            j(cap, "provenance", "identity_revision"),
        ),
        same(
            j(original, *measurement, "source_result_fingerprint"),
            j(cap, "recording", "derivation_result_fingerprint"),
        ),
        same(j(original, "actor"), j(cap, "recording", "ledger", "actor")),
        same(j(original, "details", "configuration"), j("c.canonical_configuration")),
        f"{t(original, 'request_id')}=NEW.original_request_id",
        same(j(without_config), expected),
        f"({t(point, 'posting_configuration_fingerprint')} IS NULL OR "
        f"{t(point, 'posting_configuration_fingerprint')}=c.fingerprint)",
        f"{size}=NEW.original_body_bytes",
        same(j("NEW.canonical_tombstone"), marker),
    ]
    for field in (
        "id",
        "event_id",
        "node_id",
        "revision",
        "fingerprint",
        "previous_fingerprint",
        "recorded_at",
    ):
        if field == "recorded_at":
            conditions.append(f"{instant(t(original, field))}={instant('e.' + field)}")
        elif field == "revision":
            conditions.append(f"CAST({t(original, field)} AS TEXT)=CAST(e.{field} AS TEXT)")
        else:
            conditions.append(same(t(original, field), "e." + field))
    conditions.append(f"{t(original, 'details', 'kind')}='measurement'")
    for field in ("node_id", "gpu_uuid", "owner_id"):
        conditions.append(same(t(original, *measurement, field), "e." + field))
    for field in ("start_at", "end_at"):
        conditions.append(f"{instant(t(original, *measurement, field))}={instant('e.' + field)}")
    conditions.append(
        f"CAST({t(original, *measurement, 'observed_microseconds')} AS TEXT)="
        "CAST(e.observed_microseconds AS TEXT)"
    )
    return (
        f"SELECT 1 FROM {ORIGINAL} e JOIN usage_derivation_retirements r ON "
        "r.node_id=e.node_id JOIN usage_week_retention_work w ON w.id=r.work_id "
        "JOIN usage_recording_jobs job ON job.id=r.operation_id "
        "JOIN usage_derivation_retirement_work previous ON previous.work_id=w.id "
        f"JOIN {WORK} progress ON progress.work_id=w.id JOIN usage_ledger_segments s ON "
        f"s.id=NEW.segment_id JOIN {CONFIG} c ON "
        "c.fingerprint=NEW.posting_configuration_fingerprint "
        "WHERE " + " AND ".join(conditions)
    )


def pg():
    return op.get_bind().dialect.name == "postgresql"


def j(value, *path):
    if not path:
        return f"({value}::jsonb)" if pg() else f"json({value})"
    return (
        f"({value}::jsonb#>'{{{','.join(path)}}}')"
        if pg()
        else f"json_extract({value},'$"
        + "".join("[" + part + "]" if part.isdecimal() else "." + part for part in path)
        + "')"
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
            name="ck_ledger_entry_retirement_work_state",
        ),
    )
    op.create_index("ix_ledger_entry_retirement_due", WORK, ["state", "available_at"])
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
            "CREATE FUNCTION aris_ledger_entry_retirement_progress() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN "
            + f"IF ({work_guard}) THEN RETURN NEW; END IF; END IF; "
            + "RAISE EXCEPTION 'ledger entry maintenance input is immutable' USING "
            "ERRCODE='23000'; END $$"
        )
        for event, level, suffix in (
            ("UPDATE OR DELETE", "ROW", "rows"),
            ("TRUNCATE", "STATEMENT", "truncate"),
        ):
            op.execute(
                f"CREATE TRIGGER ledger_entry_retirement_progress_{suffix} BEFORE "
                f"{event} ON {WORK} FOR EACH {level} EXECUTE FUNCTION "
                f"aris_ledger_entry_retirement_progress()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER ledger_entry_retirement_progress_update BEFORE UPDATE ON "
            f"{WORK} WHEN NOT ({work_guard}) BEGIN SELECT RAISE(ABORT,'ledger entry "
            f"maintenance input is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER ledger_entry_retirement_progress_delete BEFORE DELETE ON "
            f"{WORK} BEGIN SELECT RAISE(ABORT,'ledger entry maintenance input is "
            f"immutable'); END"
        )
    op.create_table(
        CONFIG,
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("canonical_configuration", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(canonical_configuration)>0 AND "
            "length(canonical_configuration)<=2048",
            name="ck_retained_posting_configuration",
        ),
    )
    op.create_table(
        TABLE,
        sa.Column("entry_id", sa.String(36), sa.ForeignKey(ORIGINAL + ".id"), primary_key=True),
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
        sa.Column(
            "segment_id", sa.String(36), sa.ForeignKey("usage_ledger_segments.id"), nullable=False
        ),
        sa.Column(
            "posting_configuration_fingerprint",
            sa.String(64),
            sa.ForeignKey(CONFIG + ".fingerprint"),
            nullable=False,
        ),
        sa.Column("segment_fingerprint", sa.String(64), nullable=False),
        sa.Column("derivation_retirement_fingerprint", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("original_request_id", sa.String(128), nullable=False),
        sa.Column("original_body_bytes", sa.BigInteger(), nullable=False),
        sa.Column("canonical_tombstone", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(fingerprint)=64 AND length(derivation_retirement_fingerprint)=64 AND "
            "original_body_bytes>0 AND original_body_bytes<=65536 AND "
            "length(segment_fingerprint)=64 AND length(posting_configuration_fingerprint)=64 AND "
            "length(canonical_tombstone)>0 AND length(canonical_tombstone)<=1024",
            name="ck_ledger_entry_retirement_content",
        ),
    )
    original_guard(True)
    immutable(TABLE, "ledger_entry_retirement")
    immutable(CONFIG, "retained_posting_configuration")
    config_source = f"SELECT 1 FROM {ORIGINAL} e WHERE e.kind='measurement' AND " + same(
        j("e.canonical_entry", "details", "configuration"), j("NEW.canonical_configuration")
    )
    apply = f"UPDATE {ORIGINAL} SET canonical_entry=NEW.canonical_tombstone WHERE id=NEW.entry_id;"
    if pg():
        op.execute(
            "CREATE FUNCTION aris_ledger_entry_retirement_insert() RETURNS trigger "
            "LANGUAGE plpgsql "
            "AS $$ BEGIN IF NOT EXISTS (" + binding() + ") THEN RAISE EXCEPTION "
            "'ledger entry retirement source differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER ledger_entry_retirement_insert BEFORE INSERT ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_ledger_entry_retirement_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_ledger_entry_retirement_apply() RETURNS trigger LANGUAGE plpgsql "
            "AS $$ BEGIN "
            + apply
            + " IF NOT FOUND THEN RAISE EXCEPTION 'ledger entry body is unavailable' "
            "USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER ledger_entry_retirement_apply AFTER INSERT ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_ledger_entry_retirement_apply()"
        )
        op.execute(
            "CREATE FUNCTION aris_retained_posting_configuration_insert() RETURNS trigger "
            "LANGUAGE plpgsql "
            "AS $$ BEGIN IF NOT EXISTS (" + config_source + ") THEN RAISE EXCEPTION "
            "'original posting configuration differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER retained_posting_configuration_insert BEFORE INSERT ON {CONFIG} "
            "FOR EACH ROW EXECUTE FUNCTION aris_retained_posting_configuration_insert()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER ledger_entry_retirement_insert BEFORE INSERT ON {TABLE} "
            "WHEN NOT EXISTS "
            f"({binding()}) BEGIN SELECT RAISE(ABORT,'ledger entry retirement source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER ledger_entry_retirement_apply AFTER INSERT ON {TABLE} "
            f"BEGIN {apply} END"
        )
        op.execute(
            f"CREATE TRIGGER retained_posting_configuration_insert BEFORE INSERT ON {CONFIG} "
            f"WHEN NOT EXISTS ({config_source}) BEGIN "
            "SELECT RAISE(ABORT,'original posting configuration differs'); END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError("Retired ledger entry bodies require the new schema; use forward repair")
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(CONFIG)
    op.drop_table(WORK)
    if pg():
        for name in ("insert", "apply", "immutable", "progress"):
            op.execute("DROP FUNCTION aris_ledger_entry_retirement_" + name + "()")
        for name in ("insert", "immutable"):
            op.execute("DROP FUNCTION aris_retained_posting_configuration_" + name + "()")
        op.execute("DROP FUNCTION aris_ledger_entry_immutable()")
