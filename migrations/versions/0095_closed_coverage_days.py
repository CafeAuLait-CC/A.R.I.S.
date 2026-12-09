"""Retire original closed-day stream leaves under an immutable saved-day seal."""

import sqlalchemy as sa
from alembic import op

revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None
WORK = "usage_coverage_day_retirements"
STEPS = "usage_coverage_stream_steps"
FRAGMENTS = "usage_coverage_fragments"


def pg():
    return op.get_bind().dialect.name == "postgresql"


def j(value, path):
    return (
        f"({value}::jsonb#>'{{{path.replace('.', ',')}}}')"
        if pg()
        else f"json_extract({value},'$.{path}')"
    )


def t(value, path):
    return f"({value}::jsonb#>>'{{{path.replace('.', ',')}}}')" if pg() else j(value, path)


def equal(a, b):
    return f"{a} IS NOT DISTINCT FROM {b}" if pg() else f"{a} IS {b}"


def value(a):
    return f"{a}.value"


def items(raw, alias="member"):
    return (
        f"jsonb_array_elements({raw}::jsonb->'steps') {alias}(value)"
        if pg()
        else f"json_each({raw},'$.steps') {alias}"
    )


def stamp(v):
    return f"({v})::timestamptz" if pg() else f"julianday({v})"


def size(v):
    return f"octet_length({v})" if pg() else f"length(CAST({v} AS BLOB))"


def position_document(alias="last"):
    """Canonical original final position from its genuine immutable producer step."""
    raw = alias + ".canonical_step"

    def quoted(path):
        return f"COALESCE(({j(raw, path)})::text,'null')" if pg() else f"json_quote({t(raw, path)})"

    def boolean(condition):
        return f"(CASE WHEN {condition} THEN 'true' ELSE 'false' END)"

    fields = {
        "assessment_scope": "'\"incremental_source_window_progress\"'",
        "covered_until": quoted("covered_until"),
        "has_unknown": boolean(
            "CAST("
            + t(raw, "before.has_unknown")
            + " AS BOOLEAN) OR ("
            + t(raw, "fragment.id")
            + " IS NOT NULL AND NOT CAST("
            + t(raw, "fragment.locally_complete")
            + " AS BOOLEAN))"
        ),
        "last_step": "'{\"fingerprint\":'||"
        + quoted("fingerprint")
        + "||',\"id\":'||"
        + quoted("request.id")
        + "||'}'",
        "max_observed_at": quoted("max_observed_at"),
        "quota_usage_available": "'false'",
        "requires_rebuild": boolean("CAST(" + t(raw, "requires_rebuild") + " AS BOOLEAN)"),
        "revision": f"CAST({alias}.revision AS TEXT)",
        "source": "'{\"fingerprint\":'||"
        + quoted("source.fingerprint")
        + "||',\"id\":'||"
        + quoted("source.request.id")
        + "||',\"last_seq\":'||CAST("
        + t(raw, "source.last_seq")
        + " AS TEXT)||',\"revision\":'||CAST("
        + t(raw, "source.revision")
        + " AS TEXT)||'}'",
        "source_prefix_complete": "'false'",
        "stream_fingerprint": quoted("before.stream_fingerprint"),
        "stream_id": quoted("request.stream_id"),
        "updated_at": quoted("created_at"),
    }
    return (
        "('{'||"
        + "||','||".join(
            "'\"" + name + "\":'||(" + expr + ")" for name, expr in sorted(fields.items())
        )
        + "||'}')"
    )


def position_fingerprint(alias="last"):
    raw = position_document(alias)
    prefix = b"aris.lyra.trace.consumer.coverage_stream_position\0".hex()
    return (
        f"encode(sha256(decode('{prefix}','hex')||convert_to({raw},'UTF8')),'hex')"
        if pg()
        else f"aris_sha256(CAST(X'{prefix}' AS TEXT)||{raw})"
    )


def closed_source_guard(expand):
    """Add exactly one genuine consolidated-day branch to the unchanged 0087 guard."""
    old = (
        "EXISTS (SELECT 1 FROM usage_day_detail_retirements detail JO"
        "IN usage_coverage_build_plans plan "
        "ON plan.id="
        + t("detail.canonical_request", "build_plan_id")
        + " WHERE detail.snapshot_id=h.snapshot_id AND detail.node_id=NEW.node_id AND "
        + t("c.value", "configuration_fingerprint")
        + "="
        + t("plan.canonical_plan", "request.expected_configuration_fingerprint")
        + ")"
    )
    common = [
        "detail.snapshot_id=h.snapshot_id",
        "detail.node_id=NEW.node_id",
        "detail.work_id=NEW.work_id",
        "s.node_id=NEW.node_id",
        "last.stream_id=s.id",
        "last.revision=s.revision",
        t("h.canonical_provenance", "consolidated_source.stream_fingerprint") + "=s.fingerprint",
        t("h.canonical_provenance", "consolidated_source.position_fingerprint")
        + "="
        + position_fingerprint(),
        t("s.canonical_plan", "request.expected_configuration_fingerprint")
        + "="
        + t("c.value", "configuration_fingerprint"),
        equal(j("s.canonical_plan", "configuration"), j("h.canonical_provenance", "configuration")),
        equal(j("s.canonical_plan", "request.query"), j("h.canonical_provenance", "query")),
        stamp(t("last.canonical_step", "covered_until")) + "=" + stamp("s.end_at"),
        "NOT CAST(" + t("last.canonical_step", "requires_rebuild") + " AS BOOLEAN)",
        "s.revision>0",
    ]
    alternative = (
        "EXISTS(SELECT 1 FROM usage_day_detail_retirements detail JOI"
        "N usage_coverage_streams s ON s.id="
        + t("h.canonical_provenance", "consolidated_source.stream_id")
        + " JOIN usage_coverage_stream_steps last ON last.id=s.last_step_id WHERE "
        + " AND ".join(common)
        + ")"
    )
    replacement = "(" + old + " OR " + alternative + ")"
    connection = op.get_bind()
    definition = (
        connection.scalar(
            sa.text("SELECT pg_get_functiondef('aris_closed_work_update()'::regprocedure)")
        )
        if pg()
        else connection.scalar(
            sa.text(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='closed_work_update'"
            )
        )
    )
    find, sub = (old, replacement) if expand else (replacement, old)
    if definition is None or definition.count(find) != 1:
        raise RuntimeError("Original closed-source guard differs; refusing broad replacement")
    definition = definition.replace(find, sub, 1)
    if not pg():
        op.execute("DROP TRIGGER closed_work_update")
    op.execute(definition)


def owns_source_gate():
    if not pg():
        return "1=1"
    prefix = b"aris.lyra.coverage.day.source\0".hex()
    config = t("NEW.canonical_seal", "state.plan.request.expected_configuration_fingerprint")
    key = (
        f"(('x'||substr(encode(sha256(decode('{prefix}','hex')||"
        f"convert_to({config},'UTF8')),'hex'),1,16))::bit(64)::bigint)"
    )
    return (
        "EXISTS(SELECT 1 FROM pg_locks own WHERE own.pid=pg_backend_pid() "
        "AND own.locktype='advisory' AND own.mode='ExclusiveLock' AND own.granted "
        f"AND own.objsubid=1 AND own.classid::bigint=(({key}>>32)&4294967295) "
        f"AND own.objid::bigint=({key}&4294967295))"
    )


def authority(alias="NEW"):
    raw = alias + ".canonical_seal"
    # Keep the SQL independent of Python readers and bind exact immutable originals.
    common = [
        "parent.state='completed'",
        "parent.stage='done'",
        "c.state='completed'",
        "CAST(" + t("parent.canonical_detail", "proof_day_index") + " AS BIGINT)=7",
        t(raw, "work_id") + "=parent.id",
        t(raw, "work_fingerprint") + "=parent.fingerprint",
        t(raw, "closed_receipt_fingerprint") + "=c.receipt_fingerprint",
        t(raw, "provenance_fingerprint") + "=p.fingerprint",
        t(raw, "snapshot_id") + "=p.snapshot_id",
        t(raw, "fingerprint") + f"={alias}.fingerprint",
        equal(
            j(raw, "state.plan"), "s.canonical_plan::jsonb" if pg() else "json(s.canonical_plan)"
        ),
        t("p.canonical_provenance", "consolidated_source.stream_id") + "=s.id",
        t("p.canonical_provenance", "consolidated_source.stream_fingerprint") + "=s.fingerprint",
        t("p.canonical_provenance", "consolidated_source.position_fingerprint")
        + "="
        + t(raw, "state.position.fingerprint"),
        t(raw, "scope.plan_id") + "=parent.plan_id",
        equal(j(raw, "scope.source"), j("parent.canonical_request", "source")),
        t(raw, "scope.definition_fingerprint")
        + "="
        + t("parent.canonical_request", "definition_fingerprint"),
        equal(j(raw, "scope.trace"), j("x.canonical_checkpoint", "configuration")),
        equal(j(raw, "scope.trace"), j(raw, "state.plan.configuration.trace")),
        equal(j(raw, "state.plan.configuration"), j("p.canonical_provenance", "configuration")),
        t(raw, "source_prefix.id") + "=x.id",
        t(raw, "source_prefix.fingerprint") + "=x.fingerprint",
        "tail.stream_id=s.id AND tail.revision=s.revision",
        t(raw, "state.position.fingerprint") + "=" + position_fingerprint("tail"),
        equal(j(raw, "state.position.source"), j(position_document("tail"), "source")),
        t(raw, "state.position.last_step.fingerprint") + "=tail.fingerprint",
        "x.through_revision=CAST(" + t(raw, "state.position.source.revision") + " AS BIGINT)",
        t(raw, "source_prefix.attestation_id") + "=" + t(raw, "state.position.source.id"),
        t(raw, "source_prefix.attestation_fingerprint")
        + "="
        + t(raw, "state.position.source.fingerprint"),
        "s.revision=CAST(" + t(raw, "state.position.revision") + " AS BIGINT)",
        "s.last_step_id=" + t(raw, "state.position.last_step.id"),
        stamp(t(raw, "state.position.covered_until")) + "=" + stamp("s.end_at"),
        "NOT CAST(" + t(raw, "state.position.requires_rebuild") + " AS BOOLEAN)",
        stamp("s.end_at") + "<=" + stamp(t(raw, "before")),
        stamp("s.created_at") + "<" + stamp(t(raw, "before")),
        stamp(t(raw, "state.position.updated_at")) + "<" + stamp(t(raw, "before")),
        stamp("c.sealed_before") + ">=" + stamp("s.end_at"),
        stamp("c.covered_since") + "<=" + stamp("s.start_at"),
        stamp(t(raw, "sealed_at")) + ">=" + stamp(t(raw, "before")),
    ]
    for key, path in (
        ("attestation_id", "request.id"),
        ("attestation_fingerprint", "fingerprint"),
        ("through_revision", "revision"),
        ("last_seq", "last_seq"),
    ):
        actual = (
            t("x.canonical_checkpoint", "proofs.-1." + path)
            if pg()
            else "json_extract(x.canonical_checkpoint,'$.proofs[#-1]." + path + "')"
        )
        common.append(t(raw, "source_prefix." + key) + "=" + actual)
    zone = t(raw, "scope.timezone")
    keep = t(raw, "scope.keep_complete_weeks")
    cutoff = (
        (
            f"((date_trunc('week',CURRENT_TIMESTAMP AT TIME ZONE {zone})-"
            f"CAST({keep} AS BIGINT)*INTERVAL '1 week') AT TIME ZONE {zone})"
        )
        if pg()
        else f"aris_week_start(CURRENT_TIMESTAMP,{zone},{keep})"
    )
    common.append(stamp(t(raw, "before")) + "<=" + stamp(cutoff))
    return (
        "EXISTS (SELECT 1 FROM usage_coverage_streams s JOIN usage_day_snapshot_provenance p "
        f"ON p.snapshot_id={alias}.snapshot_id JOIN usage_day_detail_retirements d "
        "ON d.snapshot_id=p.snapshot_id "
        "JOIN usage_week_retention_work parent ON parent.id=d.work_id"
        " JOIN usage_closed_ledger_work c ON c.work_id=parent.id "
        "JOIN usage_coverage_stream_steps tail ON tail.id=s.last_step_id "
        f"JOIN usage_source_prefix_checkpoints x ON x.id={alias}.prefix_id "
        f"WHERE s.id={alias}.stream_id "
        f"AND parent.id={alias}.work_id AND " + " AND ".join(common) + ")"
    )


def batch_valid():
    raw = "NEW.canonical_batch"
    v = value("member")
    length = (
        f"jsonb_array_length({raw}::jsonb->'steps')"
        if pg()
        else f"json_array_length({raw},'$.steps')"
    )
    conditions = [
        "s.stream_id=NEW.stream_id",
        "s.id=" + t(v, "id"),
        "s.fingerprint=" + t(v, "fingerprint"),
        "s.revision=CAST(" + t(v, "revision") + " AS BIGINT)",
        "s.revision>NEW.after_revision",
        f"s.revision<=NEW.after_revision+{length}",
        equal("s.fragment_id", t(v, "fragment_id")),
        "s.event_id=" + t(v, "event_id"),
        "CAST("
        + t(v, "canonical_bytes")
        + " AS BIGINT)="
        + size("s.canonical_step")
        + "+COALESCE("
        + size("f.canonical_fragment")
        + ",0)",
        "(s.fragment_id IS NULL OR (f.id=s.fragment_id AND f.fingerprint="
        + t(v, "fragment_fingerprint")
        + "))",
        "NOT EXISTS(SELECT 1 FROM usage_coverage_stream_steps shared "
        "WHERE shared.fragment_id=f.id AND shared.stream_id<>NEW.stre"
        "am_id)",
    ]
    first = (
        f"EXISTS(SELECT 1 FROM {STEPS} first WHERE first.stream_id=NEW.stream_id "
        "AND first.revision=NEW.after_revision+1 AND "
        + equal(
            j("first.canonical_step", "before"),
            "NEW.canonical_cursor::jsonb" if pg() else "json(NEW.canonical_cursor)",
        )
        + ")"
    )
    return (
        f"{size(raw)}<=32768 AND {length} BETWEEN 1 AND 32 AND {first} AND (SELECT count(DISTINCT "
        + t(v, "id")
        + f") FROM {items(raw)})={length} AND NOT EXISTS(SELECT 1 FROM {items(raw)} "
        + f"LEFT JOIN {STEPS} s ON s.id="
        + t(v, "id")
        + f" LEFT JOIN {FRAGMENTS} f ON f.id=s.fragment_id WHERE NOT COALESCE(("
        + " AND ".join(conditions)
        + "),false))"
    )


def checked(table, label, events, condition):
    if pg():
        op.execute(
            f"CREATE FUNCTION aris_coverage_day_{label}() RETURNS trigger LANGUAGE plpgsql AS $$ "
            f"BEGIN IF NOT COALESCE(({condition}),false) THEN RAISE EXCEPTION "
            "'coverage day retirement scope differs' USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER coverage_day_{label} BEFORE {events} ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION aris_coverage_day_{label}()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER coverage_day_{label} BEFORE {events} ON {table} "
            f"WHEN NOT COALESCE(({condition}),0) BEGIN SELECT "
            "RAISE(ABORT,'coverage day retirement scope differs'); END"
        )


def delete_condition(fragment=False):
    v = value("member")
    condition = (
        t(v, "fragment_id")
        + "=OLD.id AND "
        + t(v, "fragment_fingerprint")
        + "=OLD.fingerprint AND NOT EXISTS(SELECT 1 FROM usage_coverage"
        "_stream_steps retained WHERE retained.fragment_id=OLD.id)"
        if fragment
        else t(v, "id")
        + "=OLD.id AND "
        + t(v, "fingerprint")
        + "=OLD.fingerprint AND OLD.stream_id=w.stream_id AND OLD.revision>w.after_revision"
    )
    return (
        f"EXISTS(SELECT 1 FROM {WORK} w, {items('w.canonical_batch')} "
        f"WHERE w.state='running' AND w.transient_guard=1 AND {condition})"
    )


def upgrade():
    closed_source_guard(True)
    op.create_table(
        WORK,
        sa.Column(
            "stream_id", sa.String(36), sa.ForeignKey("usage_coverage_streams.id"), primary_key=True
        ),
        sa.Column(
            "snapshot_id",
            sa.String(36),
            sa.ForeignKey("usage_day_snapshot_provenance.snapshot_id"),
            unique=True,
            nullable=False,
        ),
        sa.Column(
            "work_id",
            sa.String(36),
            sa.ForeignKey("usage_closed_ledger_work.work_id"),
            nullable=False,
        ),
        sa.Column(
            "prefix_id",
            sa.String(36),
            sa.ForeignKey("usage_source_prefix_checkpoints.id"),
            nullable=False,
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_seal", sa.Text(), nullable=False),
        sa.Column("canonical_cursor", sa.Text(), nullable=False),
        sa.Column("after_revision", sa.BigInteger(), nullable=False),
        sa.Column("retired_fragments", sa.BigInteger(), nullable=False),
        sa.Column("removed_bytes", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column(
            "transient_guard",
            sa.Integer(),
            sa.ForeignKey("usage_closed_ledger_guard.id", deferrable=True, initially="DEFERRED"),
        ),
        sa.Column("canonical_batch", sa.Text()),
        sa.Column("available_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('ready','running','blocked','completed','failed') "
            "AND failures BETWEEN 0 AND 3 AND after_revision>=0 AND retir"
            "ed_fragments>=0 AND removed_bytes>=0 AND length(fingerprint)"
            "=64 AND length(canonical_seal) BETWEEN 1 AND 65536 AND lengt"
            "h(canonical_cursor) BETWEEN 1 AND 8192 AND updated_at>=creat"
            "ed_at AND ((state='running' AND transient_guard=1 AND canoni"
            "cal_batch IS NOT NULL) OR (state<>'running' AND transient_gu"
            "ard IS NULL AND canonical_batch IS NULL))",
            name="ck_coverage_day_retirement",
        ),
    )
    op.create_index("ix_coverage_day_retirement_due", WORK, ["state", "available_at"])
    initial = (
        "NEW.state='ready' AND NEW.after_revision=0 AND NEW.failures="
        "0 AND NEW.retired_fragments=0 AND NEW.removed_bytes=0 AND "
        + authority()
        + " AND (SELECT count(*) FROM usage_coverage_stream_steps s WHE"
        "RE s.stream_id=NEW.stream_id)=CAST("
        + t("NEW.canonical_seal", "state.position.revision")
        + " AS BIGINT) AND "
        + "CAST("
        + t("NEW.canonical_cursor", "revision")
        + " AS BIGINT)=0 AND "
        + t("NEW.canonical_cursor", "stream_id")
        + "=NEW.stream_id"
    )
    initial += (
        " AND "
        + owns_source_gate()
        + " AND EXISTS(SELECT 1 FROM usage_coverage_stream_steps first "
        "WHERE first.stream_id=NEW.stream_id AND first.revision=1 AND"
        " "
        + equal(
            j("first.canonical_step", "before"),
            "NEW.canonical_cursor::jsonb" if pg() else "json(NEW.canonical_cursor)",
        )
        + ")"
    )
    checked(WORK, "insert", "INSERT", initial)
    fixed = " AND ".join(
        equal("NEW." + v, "OLD." + v)
        for v in (
            "stream_id",
            "snapshot_id",
            "work_id",
            "prefix_id",
            "fingerprint",
            "canonical_seal",
            "created_at",
        )
    )
    unchanged = " AND ".join(
        equal("NEW." + v, "OLD." + v)
        for v in ("after_revision", "canonical_cursor", "retired_fragments", "removed_bytes")
    )
    running = (
        f"NEW.state='running' AND OLD.state IN ('ready','blocked') AND {unchanged} AND "
        + authority()
        + " AND "
        + batch_valid()
        + " AND "
        + owns_source_gate()
    )
    safe = (
        "OLD.state IN ('ready','blocked') AND "
        f"NEW.state IN ('ready','blocked','failed') AND {unchanged}"
    )
    gone = (
        f"NOT EXISTS(SELECT 1 FROM {items('OLD.canonical_batch')} JOIN {STEPS} s ON s.id="
        + t(value("member"), "id")
        + ")"
    )
    gone += (
        f" AND NOT EXISTS(SELECT 1 FROM {items('OLD.canonical_batch')} JOIN {FRAGMENTS} f ON f.id="
        + t(value("member"), "fragment_id")
        + ")"
    )
    length = (
        "jsonb_array_length(OLD.canonical_batch::jsonb->'steps')"
        if pg()
        else "json_array_length(OLD.canonical_batch,'$.steps')"
    )
    end = "CAST(" + t("NEW.canonical_seal", "state.position.revision") + " AS BIGINT)"
    cursor = (
        f"((NEW.after_revision={end} AND "
        + equal(
            "NEW.canonical_cursor::jsonb" if pg() else "json(NEW.canonical_cursor)",
            j("NEW.canonical_seal", "state.position"),
        )
        + f") OR EXISTS(SELECT 1 FROM {STEPS} next WHERE next.stream_id=NEW.stream_id "
        + "AND next.revision=NEW.after_revision+1 AND "
        + equal(
            j("next.canonical_step", "before"),
            "NEW.canonical_cursor::jsonb" if pg() else "json(NEW.canonical_cursor)",
        )
        + "))"
    )
    finish = (
        "OLD.state='running' AND NEW.state IN ('ready','completed') AND "
        f"NEW.after_revision=OLD.after_revision+{length} AND NEW.after_revision<={end} "
        f"AND {gone} AND {cursor} AND ((NEW.state='completed')=(NEW.after_revision={end}))"
    )
    finish += (
        " AND NEW.removed_bytes=OLD.removed_bytes+(SELECT sum(CAST("
        + t(value("member"), "canonical_bytes")
        + f" AS BIGINT)) FROM {items('OLD.canonical_batch')}) AND "
        + "NEW.retired_fragments=OLD.retired_fragments+"
        + f"(SELECT count(*) FROM {items('OLD.canonical_batch')} WHERE "
        + t(value("member"), "fragment_id")
        + " IS NOT NULL) AND "
        + owns_source_gate()
    )
    checked(
        WORK,
        "update",
        "UPDATE",
        f"{fixed} AND NEW.failures>=OLD.failures AND NEW.failures<=OLD.failures+1 "
        f"AND ({running} OR {safe} OR {finish})",
    )
    checked(WORK, "no_delete", "DELETE", "false")
    if pg():
        op.execute(
            f"CREATE TRIGGER coverage_day_no_truncate BEFORE TRUNCATE ON {WORK} "
            "FOR EACH STATEMENT EXECUTE FUNCTION aris_coverage_day_no_delete()"
        )
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_usage_fragment_immutable() R"
            "ETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='DELETE"
            "' AND "
            + delete_condition(True)
            + " THEN RETURN OLD; END IF; RAISE EXCEPTION 'usage fragment is"
            " immutable' USING ERRCODE='23000'; END $$"
        )
        # Preserve the original stream cursor update contract exactly.
        from importlib.util import module_from_spec, spec_from_file_location
        from pathlib import Path

        spec = spec_from_file_location(
            "original_stream94", Path(__file__).with_name("0061_incremental_coverage_streams.py")
        )
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        same_fixed = " AND ".join(equal("NEW." + f, "OLD." + f) for f in module.FIXED)
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_coverage_stream_guard() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN "
            "IF TG_TABLE_NAME='usage_coverage_stream_steps' AND TG_OP='DELETE' THEN IF "
            + delete_condition()
            + " THEN RETURN OLD; END IF; END IF; "
            "IF TG_TABLE_NAME='usage_coverage_streams' AND TG_OP='UPDATE' THEN IF "
            + same_fixed
            + " AND NEW.revision=OLD.revision+1 AND EXISTS(SELECT 1 FROM us"
            "age_coverage_stream_steps s WHERE s.id=NEW.last_step_id AND "
            "s.stream_id=OLD.id AND s.revision=NEW.revision) THEN RETURN "
            "NEW; END IF; END IF; RAISE EXCEPTION 'coverage stream journa"
            "l is immutable' USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER coverage_stream_step_delete")
        op.execute("DROP TRIGGER usage_fragments_no_delete")
        checked(STEPS, "step_delete", "DELETE", delete_condition())
        checked(FRAGMENTS, "fragment_delete", "DELETE", delete_condition(True))


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {WORK}")):
        raise RuntimeError("Closed coverage day seals prevent downgrade")
    closed_source_guard(False)
    if pg():
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_usage_fragment_immutable() R"
            "ETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION "
            "'usage fragment is immutable' USING ERRCODE='23000'; END $$"
        )
        # No sealed history exists; restore the same 0061 function body without DDL/table changes.
        from importlib.util import module_from_spec, spec_from_file_location
        from pathlib import Path

        spec = spec_from_file_location(
            "original_stream94_down",
            Path(__file__).with_name("0061_incremental_coverage_streams.py"),
        )
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        fields = ",".join("NEW." + f for f in module.FIXED)
        old = ",".join("OLD." + f for f in module.FIXED)
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_coverage_stream_guard() RETU"
            "RNS trigger LANGUAGE plpgsql AS $$ BEGIN IF TG_TABLE_NAME='u"
            "sage_coverage_streams' AND TG_OP='UPDATE' THEN IF ROW("
            + fields
            + ") IS NOT DISTINCT FROM ROW("
            + old
            + ") AND NEW.revision=OLD.revision+1 AND EXISTS(SELECT 1 FROM u"
            "sage_coverage_stream_steps s WHERE s.id=NEW.last_step_id AND"
            " s.stream_id=OLD.id AND s.revision=NEW.revision) THEN RETURN"
            " NEW; END IF; END IF; RAISE EXCEPTION 'coverage stream journ"
            "al is immutable' USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER coverage_day_step_delete")
        op.execute("DROP TRIGGER coverage_day_fragment_delete")
        for table, name in (
            (STEPS, "coverage_stream_step_delete"),
            (FRAGMENTS, "usage_fragments_no_delete"),
        ):
            op.execute(
                f"CREATE TRIGGER {name} BEFORE DELETE ON {table} "
                "BEGIN SELECT RAISE(ABORT,'immutable coverage'); END"
            )
    op.drop_table(WORK)
    if pg():
        for label in ("insert", "update", "no_delete"):
            op.execute(f"DROP FUNCTION aris_coverage_day_{label}()")
