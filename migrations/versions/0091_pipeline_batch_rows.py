"""Retire prepared batch leaves behind verified expired source positions."""

import sqlalchemy as sa
from alembic import op

revision = "0091"
down_revision = "0090"
branch_labels = None
depends_on = None
WORK = "usage_pipeline_retirement_work"
BATCH = "usage_pipeline_batches"
TEXT_FIELDS = (
    "id",
    "event_id",
    "consumer_id",
    "attestation_id",
    "segment_set_id",
    "canonical_batch",
    "fingerprint",
)


def pg():
    return op.get_bind().dialect.name == "postgresql"


def j(value, *path):
    return (
        f"({value}::jsonb#>'{{{','.join(path)}}}')"
        if pg()
        else f"json_extract({value},'$.{'.'.join(path)}')"
    )


def t(value, *path):
    return f"({value}::jsonb#>>'{{{','.join(path)}}}')" if pg() else j(value, *path)


def n(value, *path):
    return f"CAST({t(value, *path)} AS BIGINT)"


def same(a, b):
    return f"{a} IS NOT DISTINCT FROM {b}" if pg() else f"{a} IS {b}"


def instant(value):
    return f"({value})::timestamptz" if pg() else f"julianday({value})"


def size(value):
    return f"octet_length({value})" if pg() else f"length(CAST({value} AS BLOB))"


def batch_size(alias="b"):
    return "+".join(size(alias + "." + name) for name in TEXT_FIELDS)


def remaining(work="NEW.work_id", value="count(*)"):
    return (
        f"(SELECT {value} FROM {BATCH} b JOIN usage_trace_retirements r ON r.record_id=b.id WHERE "
        f"r.work_id={work})"
    )


def first_remaining(work="NEW.work_id"):
    return remaining(work, "min((SELECT s.revision FROM usage_trace_records s WHERE s.id=b.id))")


def source_scope():
    s = "NEW.canonical_scope"
    base = f"({s}::jsonb-'trace')" if pg() else f"json_remove({s},'$.trace')"
    zone, keep = t(s, "timezone"), n(s, "keep_complete_weeks")
    cutoff = (
        f"((date_trunc('week',CURRENT_TIMESTAMP AT TIME "
        f"ZONE {zone})-({keep}*INTERVAL '1 week')) AT TIME ZONE {zone})"
        if pg()
        else f"julianday(aris_week_start(CURRENT_TIMESTAMP,{zone},{keep}))"
    )
    return (
        "EXISTS (SELECT 1 FROM usage_week_retention_work parent JOIN "
        "usage_trace_retirement_work original ON original.work_id=parent.id "
        "JOIN usage_segment_set_retirement_work segments ON segments.work_id=parent.id "
        "JOIN usage_trace_capsule_work capsule ON capsule.work_id=parent.id "
        "JOIN usage_closed_ledger_work closed ON closed.work_id=parent.id "
        "WHERE parent.id=NEW.work_id "
        "AND parent.state='completed' AND parent.stage='done' AND "
        "original.state='completed' AND segments.state='completed' "
        "AND closed.state='completed' AND original.scope_fingerprint=NEW.scope_fingerprint "
        "AND segments.scope_fingerprint=NEW.scope_fingerprint AND "
        "capsule.scope_fingerprint=NEW.scope_fingerprint "
        "AND NEW.source_work_fingerprint=parent.fingerprint AND "
        + t("closed.canonical_proof", "work_fingerprint")
        + "=parent.fingerprint AND "
        + same(
            f"{s}::jsonb" if pg() else f"json({s})",
            "capsule.canonical_scope::jsonb" if pg() else "json(capsule.canonical_scope)",
        )
        + " AND "
        + same(base, j("closed.canonical_proof", "plan"))
        + " AND "
        + t(s, "plan_id")
        + "=parent.plan_id AND "
        + same(j(s, "source"), j("parent.canonical_request", "source"))
        + " AND "
        + same(
            j(s, "definition_fingerprint"), j("parent.canonical_request", "definition_fingerprint")
        )
        + " AND "
        + t(s, "source", "node_id")
        + "=closed.node_id AND "
        + same(j(s, "trace", "agent_id"), j(s, "source", "agent_id"))
        + " AND "
        + same(j(s, "trace", "node_id"), j(s, "source", "node_id"))
        + " AND NEW.closed_receipt_fingerprint=capsule.closed_receipt_fingerprint "
        "AND NEW.closed_receipt_fingerprint=closed.receipt_fingerprint "
        "AND NEW.original_count=original.retired_count AND NEW.original_count="
        "(SELECT count(*) FROM usage_trace_retirements all_sources WHERE "
        "all_sources.work_id=parent.id) "
        "AND NOT EXISTS (SELECT 1 FROM usage_trace_retirements member JOIN "
        "usage_trace_records source ON source.id=member.record_id "
        "WHERE member.work_id=parent.id AND source.consumer_id<>"
        + t(s, "trace", "consumer_id")
        + ") AND "
        + instant("closed.sealed_before")
        + "<="
        + cutoff
        + ")"
    )


def cohort_valid():
    # Inspect the actual immutable source cohort, never an unrelated global count.
    conditions = [
        "b.consumer_id=source.consumer_id",
        "b.revision=source.revision",
        t("b.canonical_batch", "assessment_scope") + "='atomic_stable_source_preparation_batch'",
        t("b.canonical_batch", "fingerprint") + "=b.fingerprint",
        t("b.canonical_batch", "request", "source", "id") + "=b.id",
        t("b.canonical_batch", "source_record_fingerprint") + "=source.fingerprint",
        n("b.canonical_batch", "revision") + "=source.revision",
        n("b.canonical_batch", "source_count") + "=source.source_count",
        n("b.canonical_batch", "last_seq") + "=source.after_seq",
        same(j("b.canonical_batch", "configuration", "trace"), j("NEW.canonical_scope", "trace")),
    ]
    return (
        f"NOT EXISTS (SELECT 1 FROM {BATCH} b JOIN usage_trace_retirements r ON r.record_id=b.id "
        "JOIN usage_trace_records source ON source.id=b.id WHERE "
        "r.work_id=NEW.work_id AND NOT COALESCE((" + " AND ".join(conditions) + "),false))"
    )


def original_bound(alias, last=False):
    if pg():
        return (
            "CAST(((CASE WHEN "
            + alias
            + ".input_in_result THEN "
            + alias
            + ".canonical_result::jsonb->'request' "
            "ELSE "
            + alias
            + ".canonical_request::jsonb END)->'sources'->"
            + ("-1" if last else "0")
            + "->>'expected_seq') AS BIGINT)"
        )
    raw = (
        f"CASE WHEN {alias}.input_in_result THEN "
        f"json_extract({alias}.canonical_result,'$.request') ELSE "
        f"{alias}.canonical_request END"
    )
    return (
        f"CAST(json_extract(({raw}),'$.sources[{'#-1' if last else '0'}].expected_seq') AS BIGINT)"
    )


def retained_pin(node, agent, first, last):
    lo, hi = original_bound("d"), original_bound("d", True)
    rlo, rhi = (
        n("r2.canonical_receipt", "provenance", "first_seq"),
        n("r2.canonical_receipt", "provenance", "last_seq"),
    )
    common = (
        f"EXISTS (SELECT 1 FROM usage_derivations d WHERE d.node_id={node} AND d.agent_id={agent} "
        "AND NOT EXISTS (SELECT 1 FROM usage_derivation_retirements r2 "
        "WHERE r2.derivation_id=d.id) AND "
    )
    return (
        common
        + f"({lo} IS NULL OR {hi} IS NULL OR {lo}<1 OR {hi}<{lo})) OR "
        + common
        + f"({lo}<={last} AND {hi}>={first})) OR "
        f"EXISTS (SELECT 1 FROM usage_derivation_retirements r2 WHERE r2.node_id={node} AND "
        f"({rlo} IS NULL OR {rhi} IS NULL OR {rlo}<1 OR {rhi}<{rlo} OR "
        f"({rlo}<={last} AND {rhi}>={first})))"
    )


def pending_pin(record, node):
    return (
        f"EXISTS (SELECT 1 FROM usage_recording_plans p WHERE "
        f"p.source_record_id={record} AND p.next_partition<p.partition_count) OR "
        "EXISTS (SELECT 1 FROM usage_stable_window_plans p WHERE "
        "p.next_window<p.planned_windows AND "
        + t("p.canonical_plan", "latest", "window", "reference", "record_id")
        + f"={record}) OR "
        "EXISTS (SELECT 1 FROM usage_recording_jobs p WHERE p.state<>'completed' AND ("
        + t("p.canonical_request", "reference", "record_id")
        + f"={record} OR "
        + t("p.canonical_request", "partition", "reference", "record_id")
        + f"={record})) OR "
        "EXISTS (SELECT 1 FROM usage_recording_jobs p JOIN "
        "usage_stable_window_acceptances a ON a.key="
        + t("p.canonical_request", "key")
        + " WHERE p.state<>'completed' AND "
        + t("a.canonical_record", "request", "window", "reference", "record_id")
        + f"={record}) OR "
        "EXISTS (SELECT 1 FROM usage_coverage_streams s JOIN usage_trace_records original ON "
        f"original.id={record} AND original.consumer_id=s.consumer_id LEFT JOIN "
        f"usage_coverage_stream_steps k ON k.id=s.last_step_id "
        f"WHERE s.node_id={node} AND (s.revision=0 OR k.id IS NULL OR k.stream_id<>s.id OR "
        f"k.revision<>s.revision OR "
        + t("k.canonical_step", "covered_until")
        + " IS NULL OR "
        + instant(t("k.canonical_step", "covered_until"))
        + "<"
        + instant("s.end_at")
        + ") AND COALESCE("
        + n("k.canonical_step", "source", "revision")
        + ",0)<=original.revision)"
    )


def owned_delete_gates(consumer):
    if not pg():
        # SQLite's original owned maintenance starts BEGIN IMMEDIATE.
        return "1=1"
    prefix = b"aris.lyra.trace.consumer.lock\x00consumer\x00".hex()
    key = (
        "(('x'||substr(encode(sha256(decode('"
        + prefix
        + "','hex')||"
        + f"convert_to({consumer},'UTF8')),'hex'),1,16))::bit(64)::bigint)"
    )

    def owns(value):
        return (
            "EXISTS (SELECT 1 FROM pg_locks owned WHERE owned.pid=pg_backend_pid() "
            "AND owned.locktype='advisory' AND owned.mode='ExclusiveLock' AND owned.granted "
            f"AND owned.objsubid=1 AND owned.classid::bigint=(({value}>>32)&4294967295) "
            f"AND owned.objid::bigint=({value}&4294967295))"
        )

    return "(" + owns(key) + " AND " + owns("417185592131185621") + ")"


def delete_scope():
    h = "r.canonical_receipt"
    src = ("source", "source")
    node, agent = (
        t("w.canonical_scope", "source", "node_id"),
        t("w.canonical_scope", "source", "agent_id"),
    )
    first, last = n(h, *src, "before_after_seq") + "+1", n(h, *src, "after_seq")
    conditions = [
        "w.state='running'",
        "w.transient_guard=1",
        owned_delete_gates("source.consumer_id"),
        "r.work_id=w.work_id",
        t(h, "assessment_scope") + "='retired_trace_capsule_detail'",
        t(h, "source", "work_id") + "=w.work_id",
        t(h, "closed_receipt_fingerprint") + "=w.closed_receipt_fingerprint",
        "closed.state='completed'",
        "closed.receipt_fingerprint=w.closed_receipt_fingerprint",
        "source.consumer_id=OLD.consumer_id",
        "source.revision=OLD.revision",
        "source.revision<cursor.revision-1",
        t(h, *src, "record_id") + "=OLD.id",
        t(h, *src, "record_fingerprint") + "=source.fingerprint",
        n(h, *src, "revision") + "=source.revision",
        n(h, *src, "after_seq") + "=source.after_seq",
        n(h, *src, "source_count") + "=source.source_count",
        same(j(h, *src, "configuration"), j("w.canonical_scope", "trace")),
        t("OLD.canonical_batch", "assessment_scope") + "='atomic_stable_source_preparation_batch'",
        t("OLD.canonical_batch", "fingerprint") + "=OLD.fingerprint",
        t("OLD.canonical_batch", "request", "source", "id") + "=OLD.id",
        t("OLD.canonical_batch", "source_record_fingerprint") + "=source.fingerprint",
        n("OLD.canonical_batch", "revision") + "=source.revision",
        n("OLD.canonical_batch", "source_count") + "=source.source_count",
        n("OLD.canonical_batch", "first_seq") + "=" + first,
        n("OLD.canonical_batch", "last_seq") + "=" + last,
        same(j("OLD.canonical_batch", "configuration", "trace"), j("w.canonical_scope", "trace")),
        t("OLD.canonical_batch", "attestation_id") + "=attestation.id",
        t("OLD.canonical_batch", "attestation_fingerprint") + "=attestation.fingerprint",
        "attestation.record_id=OLD.id",
        "segments.attestation_id=attestation.id",
        t("OLD.canonical_batch", "segment_set_id") + "=segments.id",
        t("OLD.canonical_batch", "segment_set_fingerprint") + "=segments.fingerprint",
        "NOT (" + retained_pin(node, agent, first, last) + ")",
        "NOT (" + pending_pin("OLD.id", node) + ")",
    ]
    return (
        f"EXISTS (SELECT 1 FROM {WORK} w JOIN usage_trace_retirements r ON r.record_id=OLD.id "
        "JOIN usage_trace_records source ON source.id=OLD.id JOIN "
        "usage_trace_cursors cursor ON cursor.consumer_id=source.consumer_id "
        "JOIN usage_trace_attestations attestation ON attestation.id=OLD.attestation_id "
        "JOIN usage_residency_segment_sets segments ON segments.id=OLD.segment_set_id "
        "JOIN usage_closed_ledger_work closed ON closed.work_id=w.work_id WHERE "
        + " AND ".join(conditions)
        + ")"
    )


def checked(table, label, event, condition):
    if pg():
        op.execute(
            f"CREATE FUNCTION aris_pipeline_retirement_{label}() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ "
            f"BEGIN "
            f"IF NOT COALESCE(({condition}),false) THEN RAISE EXCEPTION 'pipeline "
            f"retirement scope differs' "
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f""
            f"USING ERRCODE='23000'; "
            "END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER pipeline_retirement_{label} BEFORE {event} "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION "
            f"aris_pipeline_retirement_{label}()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER pipeline_retirement_{label} BEFORE {event} ON {table} "
            f"WHEN NOT COALESCE(({condition}),0) BEGIN "
            "SELECT RAISE(ABORT,'pipeline retirement scope differs'); END"
        )


def install_batch_guard(condition=None):
    if pg():
        allowed = (
            f"IF TG_OP='DELETE' THEN IF COALESCE(({condition}),false) "
            "THEN RETURN OLD; END IF; END IF; "
            if condition
            else ""
        )
        op.execute(
            "CREATE OR REPLACE FUNCTION "
            "aris_pipeline_batches_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            + allowed
            + "RAISE EXCEPTION 'pipeline batch history is immutable' USING ERRCODE='23000'; END $$"
        )
    else:
        op.execute("DROP TRIGGER pipeline_batches_no_delete")
        when = f" WHEN NOT COALESCE(({condition}),0)" if condition else ""
        op.execute(
            f"CREATE TRIGGER pipeline_batches_no_delete "
            f"BEFORE DELETE ON {BATCH}{when} BEGIN SELECT RAISE(ABORT,'pipeline batch "
            f"history is immutable'); END"
        )


def upgrade():
    op.create_table(
        WORK,
        sa.Column(
            "work_id",
            sa.String(36),
            sa.ForeignKey("usage_trace_capsule_work.work_id"),
            sa.ForeignKey("usage_closed_ledger_work.work_id"),
            primary_key=True,
        ),
        sa.Column(
            "transient_guard",
            sa.Integer(),
            sa.ForeignKey("usage_closed_ledger_guard.id", deferrable=True, initially="DEFERRED"),
        ),
        *(
            sa.Column(k, sa.String(64), nullable=False)
            for k in ("scope_fingerprint", "source_work_fingerprint", "closed_receipt_fingerprint")
        ),
        sa.Column("canonical_scope", sa.Text(), nullable=False),
        *(
            sa.Column(k, sa.BigInteger(), nullable=False)
            for k in (
                "original_count",
                "original_bytes",
                "after_revision",
                "retired_count",
                "removed_bytes",
            )
        ),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(64)),
        sa.CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') AND "
            "failures BETWEEN 0 AND 3 AND after_revision>=0 AND "
            "original_count BETWEEN 1 AND 65536 AND original_bytes BETWEEN 1 AND 67108864 AND "
            "retired_count BETWEEN 0 AND original_count "
            "AND removed_bytes BETWEEN 0 AND original_bytes AND "
            "length(scope_fingerprint)=64 AND "
            "length(source_work_fingerprint)=64 AND length(closed_receipt_fingerprint)=64 AND "
            "length(canonical_scope)>0 AND "
            "length(canonical_scope)<=8192 AND updated_at>=created_at AND "
            "((state='running' AND transient_guard=1) OR "
            "(state<>'running' AND transient_guard IS NULL)) AND "
            "((state IN ('ready','running','waiting') AND "
            "available_at IS NOT NULL) OR (state IN "
            "('completed','failed') AND available_at IS NULL))",
            name="ck_pipeline_retirement_work",
        ),
    )
    op.create_index("ix_pipeline_retirement_due", WORK, ["state", "available_at"])
    scope = source_scope()
    count = remaining()
    length = remaining(value="COALESCE(sum(" + batch_size() + "),0)")
    checked(
        WORK,
        "insert",
        "INSERT",
        f"({scope}) AND ({cohort_valid()}) AND NEW.state='ready' AND NEW.transient_guard IS NULL "
        f"AND NEW.after_revision=0 AND "
        f"NEW.retired_count=0 AND NEW.removed_bytes=0 "
        f"AND NEW.failures=0 AND NEW.original_count={count} AND NEW.original_bytes={length}",
    )
    fixed = " AND ".join(
        same("NEW." + k, "OLD." + k)
        for k in (
            "work_id",
            "canonical_scope",
            "scope_fingerprint",
            "source_work_fingerprint",
            "closed_receipt_fingerprint",
            "original_count",
            "original_bytes",
            "created_at",
        )
    )
    checked(
        WORK,
        "update",
        "UPDATE",
        f"({scope}) AND ({fixed}) AND OLD.state<>'completed' AND "
        f"NEW.retired_count=NEW.original_count-{count} AND "
        f"NEW.removed_bytes=NEW.original_bytes-{length} AND "
        "NEW.retired_count>=OLD.retired_count AND NEW.removed_bytes>=OLD.removed_bytes AND "
        f"(NEW.after_revision>=OLD.after_revision OR "
        f"(OLD.state='running' AND NEW.state='waiting' "
        f"AND NEW.reason='WAITING_TRACE_CAPSULE_DETAIL' "
        f"AND NEW.after_revision={first_remaining()}-1)) "
        f"AND (NEW.state<>'completed' OR {count}=0)",
    )
    if pg():
        op.execute(
            "CREATE FUNCTION "
            "aris_pipeline_retirement_no_remove() RETURNS "
            "trigger LANGUAGE plpgsql AS $$ BEGIN RAISE "
            "EXCEPTION 'pipeline retirement history is immutable' USING ERRCODE='23000'; END $$"
        )
        op.execute(
            f"CREATE TRIGGER pipeline_retirement_no_delete "
            f"BEFORE DELETE ON {WORK} FOR EACH ROW EXECUTE FUNCTION "
            f"aris_pipeline_retirement_no_remove()"
        )
        op.execute(
            f"CREATE TRIGGER "
            f"pipeline_retirement_no_truncate BEFORE "
            f"TRUNCATE ON {WORK} FOR EACH STATEMENT EXECUTE FUNCTION "
            f"aris_pipeline_retirement_no_remove()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER pipeline_retirement_no_delete "
            f"BEFORE DELETE ON {WORK} BEGIN SELECT RAISE(ABORT,'pipeline "
            f"retirement history is immutable'); END"
        )
    checked(
        BATCH,
        "no_revival",
        "INSERT",
        "NOT EXISTS (SELECT 1 FROM usage_trace_retirements r WHERE r.record_id=NEW.id AND "
        + t("r.canonical_receipt", "assessment_scope")
        + "='retired_trace_capsule_detail')",
    )
    install_batch_guard(delete_scope())


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {WORK}")):
        raise RuntimeError(
            "Pipeline retirement history prevents downgrade; discarded batches cannot be restored"
        )
    install_batch_guard()
    op.execute(
        f"DROP TRIGGER pipeline_retirement_no_revival ON {BATCH}"
        if pg()
        else "DROP TRIGGER pipeline_retirement_no_revival"
    )
    op.drop_table(WORK)
    if pg():
        for name in ("insert", "update", "no_revival", "no_remove"):
            op.execute(f"DROP FUNCTION aris_pipeline_retirement_{name}()")
