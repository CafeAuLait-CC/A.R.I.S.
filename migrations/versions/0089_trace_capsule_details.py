"""Expire named residency checkpoints inside already retired source capsules."""

import sqlalchemy as sa
from alembic import op

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None
WORK = "usage_trace_capsule_work"
CAP = "usage_trace_retirements"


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


def count_array(value):
    return (
        f"CASE WHEN jsonb_typeof({value})='array' THEN jsonb_array_length({value}) ELSE 0 END"
        if pg()
        else f"CASE WHEN json_type({value})='array' THEN json_array_length({value}) ELSE 0 END"
    )


def exact_keys(value, keys):
    names = ",".join("'" + key + "'" for key in keys)
    if pg():
        value = f"({value})::jsonb"
        kind = f"jsonb_typeof({value})='object'"
        source = (
            f"jsonb_object_keys(CASE WHEN {kind} THEN {value} ELSE '{{}}'::jsonb "
            f"END) AS object_keys(key)"
        )
    else:
        kind = f"json_type({value})='object'"
        source = f"json_each(CASE WHEN {kind} THEN {value} ELSE '{{}}' END)"
    return (
        f"({kind} AND (SELECT count(*) FROM {source})={len(keys)} AND NOT EXISTS "
        f"(SELECT 1 FROM {source} WHERE key NOT IN ({names})))"
    )


def immutable(table, label):
    if pg():
        op.execute(
            f"CREATE FUNCTION aris_trace_capsule_immutable_{label}() RETURNS trigger "
            f"LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'trace capsule metadata "
            f"is immutable' USING ERRCODE='23000'; END $$"
        )
        for event, level in [("DELETE", "ROW"), ("TRUNCATE", "STATEMENT")]:
            op.execute(
                f"CREATE TRIGGER trace_capsule_{label}_{event.lower()} BEFORE {event} ON "
                f"{table} FOR EACH {level} EXECUTE FUNCTION "
                f"aris_trace_capsule_immutable_{label}()"
            )
    else:
        op.execute(
            f"CREATE TRIGGER trace_capsule_{label}_delete BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT,'trace capsule metadata is immutable'); END"
        )


def checked(table, label, event, condition):
    if pg():
        op.execute(
            f"CREATE FUNCTION aris_trace_capsule_{label}() RETURNS trigger LANGUAGE "
            f"plpgsql AS $$ BEGIN IF NOT COALESCE(({condition}),false) THEN RAISE "
            f"EXCEPTION 'trace capsule scope differs' USING ERRCODE='23000'; END IF; "
            f"RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER trace_capsule_{label} BEFORE {event} ON {table} FOR "
            f"EACH ROW EXECUTE FUNCTION aris_trace_capsule_{label}()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER trace_capsule_{label} BEFORE {event} ON {table} WHEN "
            f"COALESCE(({condition}),0)=0 BEGIN SELECT RAISE(ABORT,'trace capsule "
            f"scope differs'); END"
        )


def has_named_detail(value):
    before = count_array(j(value, "provenance", "before", "residency", "open_runs"))
    after = count_array(j(value, "provenance", "receipt", "position", "residency", "open_runs"))
    return f"({before}+{after})>0"


def original_bound(alias, last=False):
    if pg():
        request = (
            f"CASE WHEN {alias}.input_in_result THEN {alias}.canonical_result::jsonb "
            f"-> 'request' ELSE {alias}.canonical_request::jsonb END"
        )
        return f"((({request}) -> 'sources' -> {'-1' if last else '0'} ->> 'expected_seq')::bigint)"
    request = (
        f"CASE WHEN {alias}.input_in_result THEN "
        f"json_extract({alias}.canonical_result,'$.request') ELSE "
        f"{alias}.canonical_request END"
    )
    index = "[#-1]" if last else "[0]"
    return f"CAST(json_extract({request},'$.sources{index}.expected_seq') AS BIGINT)"


def retained_derivation_pin(node, agent, first, last):
    lo, hi = original_bound("d"), original_bound("d", True)
    rlo, rhi = (
        n("r.canonical_receipt", "provenance", "first_seq"),
        n("r.canonical_receipt", "provenance", "last_seq"),
    )
    original = (
        f"EXISTS (SELECT 1 FROM usage_derivations d WHERE d.node_id={node} AND d.agent_id={agent} "
        "AND NOT EXISTS (SELECT 1 FROM usage_derivation_retirements r WHERE "
        "r.derivation_id=d.id) AND "
    )
    return (
        original
        + f"({lo} IS NULL OR {hi} IS NULL OR {lo}<1 OR {hi}<{lo})) OR "
        + original
        + f"({lo}<={last} AND {hi}>={first})) OR "
        f"EXISTS (SELECT 1 FROM usage_derivation_retirements r WHERE r.node_id={node} AND "
        f"({rlo} IS NULL OR {rhi} IS NULL OR {rlo}<1 OR {rhi}<{rlo} OR "
        f"({rlo}<={last} AND {rhi}>={first})))"
    )


def pending_pin(record):
    return (
        f"EXISTS (SELECT 1 FROM usage_recording_plans p WHERE "
        f"p.source_record_id={record} AND p.next_partition<p.partition_count) OR "
        f""
        f"EXISTS (SELECT 1 FROM usage_stable_window_plans p WHERE "
        f"p.next_window<p.planned_windows AND "
        f"{t('p.canonical_plan', 'latest', 'window', 'reference', 'record_id')}={record}) OR "
        "EXISTS (SELECT 1 FROM usage_recording_jobs p WHERE p.state<>'completed' AND ("
        f"{t('p.canonical_request', 'reference', 'record_id')}={record} OR "
        f"{t('p.canonical_request', 'partition', 'reference', 'record_id')}={record})) OR "
        "EXISTS (SELECT 1 FROM usage_recording_jobs p JOIN "
        "usage_stable_window_acceptances a ON a.key="
        f"{t('p.canonical_request', 'key')} WHERE p.state<>'completed' AND "
        f"{t('a.canonical_record', 'request', 'window', 'reference', 'record_id')}={record}) OR "
        "EXISTS (SELECT 1 FROM usage_coverage_streams s JOIN usage_trace_records original ON "
        f"original.id={record} AND original.consumer_id=s.consumer_id LEFT JOIN "
        "usage_coverage_stream_steps k ON k.id=s.last_step_id WHERE s.node_id="
        + t("OLD.canonical_receipt", "plan", "source", "node_id")
        + " AND (s.revision=0 OR k.id IS NULL OR k.stream_id<>s.id OR k.revision<>s.revision OR "
        + t("k.canonical_step", "covered_until")
        + " IS NULL OR "
        + instant(t("k.canonical_step", "covered_until"))
        + "<"
        + instant("s.end_at")
        + ") AND COALESCE("
        + n("k.canonical_step", "source", "revision")
        + ",0)<=original.revision)"
    )


def scope_binding():
    scope = "NEW.canonical_scope"
    base = f"({scope}::jsonb-'trace')" if pg() else f"json_remove({scope},'$.trace')"
    return (
        "EXISTS (SELECT 1 FROM usage_week_retention_work parent JOIN "
        "usage_trace_retirement_work original ON original.work_id=parent.id "
        "JOIN usage_segment_set_retirement_work segments ON segments.work_id=parent.id "
        "JOIN usage_closed_ledger_work closed ON closed.work_id=parent.id WHERE "
        "parent.id=NEW.work_id "
        "AND parent.state='completed' AND parent.stage='done' AND original.state='completed' "
        "AND original.scope_fingerprint=NEW.scope_fingerprint AND segments.state='completed' "
        "AND segments.scope_fingerprint=NEW.scope_fingerprint AND closed.state='completed' "
        "AND closed.receipt_fingerprint=NEW.closed_receipt_fingerprint AND "
        + same(base, j("closed.canonical_proof", "plan"))
        + " AND "
        + t(scope, "plan_id")
        + "=parent.plan_id AND "
        + same(j(scope, "source"), j("parent.canonical_request", "source"))
        + " AND "
        + same(
            j(scope, "definition_fingerprint"),
            j("parent.canonical_request", "definition_fingerprint"),
        )
        + " AND "
        + t(scope, "source", "node_id")
        + "=closed.node_id AND "
        + same(j(scope, "trace", "agent_id"), j(scope, "source", "agent_id"))
        + " AND "
        + same(j(scope, "trace", "node_id"), j(scope, "source", "node_id"))
        + ")"
    )


def update_binding():
    old, new = "OLD.canonical_receipt", "NEW.canonical_receipt"
    p = ("provenance",)
    pos = (*p, "receipt", "position")
    before = (*p, "before")
    ref = ("source",)
    src = (*ref, "source")
    checks = [
        same("NEW." + k, "OLD." + k)
        for k in ["record_id", "id", "work_id", "fingerprint", "canonical_tombstone", "retired_at"]
    ]
    checks += [
        t(old, "assessment_scope") + "='retired_trace_artifact'",
        has_named_detail(old),
        exact_keys(
            new,
            (
                "assessment_scope",
                "original_position_available",
                "source",
                "closed_receipt_fingerprint",
                "original_canonical_bytes",
                "detail_retired_at",
                "fingerprint",
            ),
        ),
        t(new, "assessment_scope") + "='retired_trace_capsule_detail'",
        t(new, "original_position_available") + ("='false'" if pg() else "=0"),
        exact_keys(
            j(new, *ref),
            (
                "assessment_scope",
                "original_position_available",
                "source",
                "retirement_id",
                "retirement_fingerprint",
                "provenance_fingerprint",
                "work_id",
                "retired_at",
            ),
        ),
        t(new, *ref, "assessment_scope") + "='trace_retirement_source_reference'",
        t(new, *ref, "original_position_available") + ("='false'" if pg() else "=0"),
        exact_keys(
            j(new, *src),
            (
                "assessment_scope",
                "original_position_available",
                "configuration",
                "record_id",
                "record_fingerprint",
                "revision",
                "before_after_seq",
                "after_seq",
                "source_count",
                "recorded_at",
                "trace_anchor_seq",
                "earliest_open_run_seq",
                "open_run_count",
            ),
        ),
        t(new, *src, "assessment_scope") + "='source_progress_reference'",
        t(new, *src, "original_position_available") + ("='false'" if pg() else "=0"),
        t(new, *ref, "retirement_id") + "=OLD.id",
        t(new, *ref, "retirement_fingerprint") + "=OLD.fingerprint",
        t(new, *ref, "provenance_fingerprint") + "=" + t(old, *p, "fingerprint"),
        t(new, *ref, "work_id") + "=OLD.work_id",
        same(instant(t(new, *ref, "retired_at")), instant("OLD.retired_at")),
        same(j(new, *src, "configuration"), j(old, *pos, "configuration")),
        t(new, *src, "record_id") + "=OLD.record_id",
        t(new, *src, "record_fingerprint") + "=" + t(old, *pos, "fingerprint"),
        n(new, *src, "revision") + "=" + n(old, *pos, "revision"),
        n(new, *src, "before_after_seq") + "=" + n(old, *before, "after_seq"),
        n(new, *src, "after_seq") + "=" + n(old, *pos, "after_seq"),
        n(new, *src, "source_count") + "=" + n(old, *p, "receipt", "source_count"),
        same(instant(t(new, *src, "recorded_at")), instant(t(old, *pos, "recorded_at"))),
        same(n(new, *src, "trace_anchor_seq"), n(old, *pos, "trace", "anchor", "reference", "seq")),
        n(new, "original_canonical_bytes") + "=" + size(old),
        size(new) + "<" + size(old),
        size(new) + "<=8192",
        f"{instant(t(new, 'detail_retired_at'))}>={instant('OLD.retired_at')}",
        f"{instant(t(new, 'detail_retired_at'))}<="
        + ("clock_timestamp()" if pg() else "julianday('now')"),
        "length(" + t(new, "fingerprint") + ")=64",
    ]
    runs = j(old, *pos, "residency", "open_runs")
    if pg():
        each = (
            f"jsonb_array_elements(CASE WHEN jsonb_typeof({runs})='array' THEN "
            f"{runs} ELSE '[]'::jsonb END) item(value)"
        )
    else:
        each = f"json_each(CASE WHEN json_type({runs})='array' THEN {runs} ELSE '[]' END) item"
    checks += [
        same(
            n(new, *src, "earliest_open_run_seq"),
            f"(SELECT min({n('item.value', 'first', 'seq')}) FROM {each})",
        ),
        n(new, *src, "open_run_count") + "=" + count_array(runs),
    ]
    node = t(old, "plan", "source", "node_id")
    agent = t(old, "plan", "source", "agent_id")
    first = n(old, *before, "after_seq") + "+1"
    last = n(old, *pos, "after_seq")
    checks += [
        f"NOT ({retained_derivation_pin(node, agent, first, last)})",
        f"NOT ({pending_pin('OLD.record_id')})",
    ]
    scope = (
        f"EXISTS (SELECT 1 FROM {WORK} w JOIN usage_trace_records s ON s.id=OLD.record_id "
        "JOIN usage_trace_cursors cursor ON cursor.consumer_id=s.consumer_id "
        "JOIN usage_closed_ledger_work closed ON closed.work_id=w.work_id "
        "WHERE w.work_id=OLD.work_id AND w.state='running' AND w.transient_guard=1 "
        "AND closed.state='completed' AND closed.receipt_fingerprint=w.closed_receipt_fingerprint "
        "AND "
        + same(j(old, "plan"), ("w.canonical_scope::jsonb" if pg() else "json(w.canonical_scope)"))
        + " AND "
        + t(new, "closed_receipt_fingerprint")
        + "=w.closed_receipt_fingerprint AND "
        + t(new, *src, "configuration", "consumer_id")
        + "=s.consumer_id AND "
        + n(new, *src, "revision")
        + "=s.revision AND "
        + n(new, *src, "after_seq")
        + "=s.after_seq AND "
        + n(new, *src, "source_count")
        + "=s.source_count AND "
        + t(new, *src, "record_fingerprint")
        + "=s.fingerprint AND "
        + "s.revision<cursor.revision-1 AND s.revision>w.after_revision AND "
        + instant(t(old, "provenance", "first_source_at"))
        + ">="
        + instant("closed.covered_since")
        + " AND "
        + f"{instant(t(old, 'provenance', 'last_source_at'))}<{instant('closed.sealed_before')})"
    )
    return " AND ".join(["(" + c + ")" for c in checks] + ["(" + scope + ")"])


def install_capsule_guard(condition):
    if pg():
        op.execute(
            "CREATE OR REPLACE FUNCTION aris_trace_retirement_immutable() RETURNS "
            "trigger LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='UPDATE' THEN IF "
            "COALESCE(("
            + condition
            + (
                "),false) THEN RETURN NEW; END IF; END IF; RAISE EXCEPTION 'trace "
                "retirement is immutable' USING ERRCODE='23000'; END $$"
            )
        )
    else:
        op.execute("DROP TRIGGER trace_retirement_no_update")
        op.execute(
            f"CREATE TRIGGER trace_retirement_no_update BEFORE UPDATE ON {CAP} WHEN "
            f"COALESCE(({condition}),0)=0 BEGIN SELECT RAISE(ABORT,'trace retirement "
            f"is immutable'); END"
        )


def upgrade():
    op.create_table(
        WORK,
        sa.Column(
            "work_id",
            sa.String(36),
            sa.ForeignKey("usage_week_retention_work.id"),
            sa.ForeignKey("usage_closed_ledger_work.work_id"),
            primary_key=True,
        ),
        sa.Column(
            "transient_guard",
            sa.Integer(),
            sa.ForeignKey("usage_closed_ledger_guard.id", deferrable=True, initially="DEFERRED"),
        ),
        sa.Column("scope_fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_scope", sa.Text(), nullable=False),
        sa.Column("closed_receipt_fingerprint", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        *(
            sa.Column(k, sa.BigInteger(), nullable=False)
            for k in ["after_revision", "retired_count", "removed_bytes"]
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(64)),
        sa.CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') AND "
            "failures BETWEEN 0 AND 3 AND after_revision>=0 AND retired_count>=0 "
            "AND removed_bytes>=0 AND length(scope_fingerprint)=64 AND "
            "length(closed_receipt_fingerprint)=64 AND length(canonical_scope)>0 "
            "AND length(canonical_scope)<=8192 AND updated_at>=created_at AND "
            "((state='running' AND transient_guard=1) OR (state<>'running' AND "
            "transient_guard IS NULL)) AND ((state IN ('ready','running','waiting') "
            "AND available_at IS NOT NULL) OR (state IN ('completed','failed') AND "
            "available_at IS NULL))",
            name="ck_trace_capsule_work",
        ),
    )
    op.create_index("ix_trace_capsule_work_due", WORK, ["state", "available_at"])
    op.create_index("ix_trace_capsule_original_work", CAP, ["work_id"])
    if pg():
        for name, table, expr in [
            (
                "ix_trace_capsule_derivation_source",
                "usage_derivations",
                "agent_id,node_id,"
                + original_bound("usage_derivations")
                + ","
                + original_bound("usage_derivations", True),
            ),
            (
                "ix_trace_capsule_retired_derivation_source",
                "usage_derivation_retirements",
                "node_id,"
                + n("canonical_receipt", "provenance", "first_seq")
                + ","
                + n("canonical_receipt", "provenance", "last_seq"),
            ),
        ]:
            op.execute(f"CREATE INDEX {name} ON {table} ({expr})")
        lo, hi = original_bound("usage_derivations"), original_bound("usage_derivations", True)
        op.execute(
            "CREATE INDEX ix_trace_capsule_unknown_derivation_source ON usage_derivations "
            f"(agent_id,node_id,id) WHERE {lo} IS NULL OR {hi} IS NULL OR {lo}<1 OR {hi}<{lo}"
        )
    else:
        lo, hi = original_bound("usage_derivations"), original_bound("usage_derivations", True)
        op.create_index(
            "ix_trace_capsule_unknown_derivation_source",
            "usage_derivations",
            ["agent_id", "node_id", "id"],
            sqlite_where=sa.text(f"{lo} IS NULL OR {hi} IS NULL OR {lo}<1 OR {hi}<{lo}"),
        )
    scope = scope_binding()
    checked(
        WORK,
        "insert",
        "INSERT",
        f"({scope}) AND NEW.state='ready' AND NEW.transient_guard IS NULL AND "
        f"NEW.after_revision=0 AND NEW.retired_count=0 AND NEW.removed_bytes=0 "
        f"AND NEW.failures=0",
    )
    fixed = " AND ".join(
        same("NEW." + k, "OLD." + k)
        for k in [
            "work_id",
            "canonical_scope",
            "scope_fingerprint",
            "closed_receipt_fingerprint",
            "created_at",
        ]
    )
    newheader = t("r.canonical_receipt", "assessment_scope") + "='retired_trace_capsule_detail'"
    count = f"(SELECT count(*) FROM {CAP} r WHERE r.work_id=NEW.work_id AND {newheader})"
    old_bytes = n("r.canonical_receipt", "original_canonical_bytes")
    current_bytes = size("r.canonical_receipt")
    removed = (
        f"(SELECT COALESCE(sum({old_bytes}-{current_bytes}),0) FROM {CAP} r "
        f"WHERE r.work_id=NEW.work_id AND {newheader})"
    )
    pending = (
        f"(SELECT min(s.revision) FROM {CAP} r JOIN usage_trace_records s ON s.id=r.record_id "
        f"WHERE r.work_id=NEW.work_id AND {has_named_detail('r.canonical_receipt')})"
    )
    update = (
        f"({scope}) AND ({fixed}) AND OLD.state<>'completed' AND "
        f"(NEW.after_revision>=OLD.after_revision OR "
        f"(OLD.state='running' AND NEW.state='waiting' AND NEW.reason='RETAINED_SOURCE_DEPENDENCY' "
        f"AND {pending} IS NOT NULL AND NEW.after_revision={pending}-1)) "
        f"AND NEW.retired_count={count} AND NEW.removed_bytes={removed} AND "
        f"NEW.retired_count>=OLD.retired_count "
        f"AND NEW.removed_bytes>=OLD.removed_bytes AND (NEW.state<>'completed' "
        f"OR {pending} IS NULL)"
    )
    checked(WORK, "update", "UPDATE", update)
    immutable(WORK, "work")
    install_capsule_guard(update_binding())


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {WORK}")):
        raise RuntimeError("trace capsule detail retirement requires forward repair")
    install_capsule_guard("false" if pg() else "0")
    op.drop_index("ix_trace_capsule_original_work", table_name=CAP)
    op.drop_index("ix_trace_capsule_unknown_derivation_source", table_name="usage_derivations")
    if pg():
        op.drop_index("ix_trace_capsule_derivation_source", table_name="usage_derivations")
        op.drop_index(
            "ix_trace_capsule_retired_derivation_source", table_name="usage_derivation_retirements"
        )
    op.drop_table(WORK)
    if pg():
        for name in ["insert", "update"]:
            op.execute(f"DROP FUNCTION aris_trace_capsule_{name}()")
        op.execute("DROP FUNCTION aris_trace_capsule_immutable_work()")
