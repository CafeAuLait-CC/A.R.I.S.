"""Retire nonresident source positions through an independent proved phase."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None
WORK = "usage_empty_trace_position_work"
SOURCES = "usage_empty_position_guard_sources"
CAP = "usage_trace_retirements"
SCOPE = "retired_empty_trace_position"


def load(name):
    spec = spec_from_file_location("empty101_" + name, Path(__file__).with_name(name + ".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def empty_detail(m, value):
    """Positive null/empty evidence; a missing or malformed field is not empty."""
    conditions = []
    for path in (
        ("provenance", "before", "residency"),
        ("provenance", "receipt", "position", "residency"),
    ):
        residency, runs = m.j(value, *path), m.j(value, *path, "open_runs")
        if m.pg():
            condition = (
                f"jsonb_typeof({residency})='null' OR "
                f"(jsonb_typeof({residency})='object' AND jsonb_typeof({runs})='array' "
                f"AND {m.count_array(runs)}=0)"
            )
        else:
            prefix = "$." + ".".join(path)
            condition = (
                f"json_type({value},'{prefix}')='null' OR "
                f"(json_type({value},'{prefix}')='object' AND "
                f"json_type({value},'{prefix}.open_runs')='array' AND "
                f"{m.count_array(runs)}=0)"
            )
        conditions.append("COALESCE((" + condition + ")," + ("false" if m.pg() else "0") + ")")
    return "(" + " AND ".join(conditions) + ")"


def empty_condition(m):
    guards = load("0100_terminal_parent_trace_pins")
    original_pin = m.pending_pin

    def pending(record):
        value = original_pin(record)
        stable = guards.stable_pin(m, record)
        terminal = stable[:-1] + " AND NOT COALESCE((" + guards.terminal_parent(m) + "),false))"
        old_join = "original.consumer_id=s.consumer_id LEFT JOIN usage_coverage_stream_steps k "
        new_join = (
            "original.consumer_id=s.consumer_id AND NOT COALESCE(("
            + guards.sealed_day(m)
            + "),false) LEFT JOIN usage_coverage_stream_steps k "
        )
        if value.count(stable) != 1 or value.count(old_join) != 1:
            raise RuntimeError("Original nonresident source gates differ")
        return value.replace(stable, terminal, 1).replace(old_join, new_join, 1)

    m.pending_pin, m.WORK = pending, WORK
    m.has_named_detail = lambda value: empty_detail(m, value)
    return m.update_binding().replace("='retired_trace_capsule_detail'", "='" + SCOPE + "'")


def definition(m, function, trigger):
    if m.pg():
        return op.get_bind().scalar(
            sa.text("SELECT pg_get_functiondef(CAST(:name AS regprocedure))"),
            {"name": function + "()"},
        )
    return op.get_bind().scalar(
        sa.text("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=:name"),
        {"name": trigger},
    )


def replace_guard(m, function, trigger, source):
    if not m.pg():
        op.execute("DROP TRIGGER " + trigger)
    op.execute(source)


def upgrade():
    m = load("0089_trace_capsule_details")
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
            name="ck_empty_trace_position_work",
        ),
    )
    op.create_index("ix_empty_trace_position_work_due", WORK, ["state", "available_at"])
    op.create_table(
        SOURCES,
        sa.Column("guard_name", sa.String(128), primary_key=True),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(definition)>0 AND length(definition)<=262144",
            name="ck_empty_position_guard_source",
        ),
    )
    original = {}
    for function, trigger in (
        ("aris_trace_retirement_immutable", "trace_retirement_no_update"),
        ("aris_pipeline_batches_immutable", "pipeline_batches_no_delete"),
    ):
        source = definition(m, function, trigger)
        if source is None or not 0 < len(source.encode()) <= 262144:
            raise RuntimeError("Original source guard is unavailable")
        original[function] = source
        op.get_bind().execute(
            sa.text(f"INSERT INTO {SOURCES}(guard_name,definition) VALUES (:name,:definition)"),
            {"name": function, "definition": source},
        )
    scope = m.scope_binding()
    m.checked(
        WORK,
        "empty_insert",
        "INSERT",
        f"({scope}) AND NEW.state='ready' AND NEW.transient_guard IS NULL AND "
        "NEW.after_revision=0 AND NEW.retired_count=0 AND NEW.removed_bytes=0 AND NEW.failures=0",
    )
    fixed = " AND ".join(
        m.same("NEW." + k, "OLD." + k)
        for k in (
            "work_id",
            "canonical_scope",
            "scope_fingerprint",
            "closed_receipt_fingerprint",
            "created_at",
        )
    )
    header = m.t("r.canonical_receipt", "assessment_scope") + "='" + SCOPE + "'"
    count = f"(SELECT count(*) FROM {CAP} r WHERE r.work_id=NEW.work_id AND {header})"
    removed = (
        f"(SELECT COALESCE(sum({m.n('r.canonical_receipt', 'original_canonical_bytes')}"
        f"-{m.size('r.canonical_receipt')}),0) FROM {CAP} r "
        f"WHERE r.work_id=NEW.work_id AND {header})"
    )
    pending = (
        f"(SELECT min(s.revision) FROM {CAP} r JOIN usage_trace_records s ON s.id=r.record_id "
        f"WHERE r.work_id=NEW.work_id AND {empty_detail(m, 'r.canonical_receipt')})"
    )
    update = (
        f"({scope}) AND ({fixed}) AND OLD.state<>'completed' AND "
        "(NEW.after_revision>=OLD.after_revision OR (OLD.state='running' AND NEW.state='waiting' "
        f"AND NEW.reason='RETAINED_SOURCE_DEPENDENCY' AND {pending} IS NOT NULL "
        f"AND NEW.after_revision={pending}-1)) AND NEW.retired_count={count} AND "
        f"NEW.removed_bytes={removed} AND NEW.retired_count>=OLD.retired_count AND "
        f"NEW.removed_bytes>=OLD.removed_bytes AND (NEW.state<>'completed' OR {pending} IS NULL)"
    )
    m.checked(WORK, "empty_update", "UPDATE", update)
    m.immutable(WORK, "empty_work")
    m.immutable(SOURCES, "empty_sources")
    m.checked(SOURCES, "empty_sources_update", "UPDATE", "false" if m.pg() else "0")
    condition = empty_condition(m)
    trace = original["aris_trace_retirement_immutable"]
    begin = "COALESCE(("
    end = "),false) THEN RETURN NEW;" if m.pg() else "),0)=0 BEGIN"
    if trace.count(end) != 1 or begin not in trace:
        raise RuntimeError("Original retired trace guard has a different shape")
    trace = trace.replace(begin, begin + "(", 1).replace(end, ") OR (" + condition + ")" + end, 1)
    replace_guard(m, "aris_trace_retirement_immutable", "trace_retirement_no_update", trace)
    pipeline = original["aris_pipeline_batches_immutable"]
    old = m.t("r.canonical_receipt", "assessment_scope") + "='retired_trace_capsule_detail'"
    if pipeline.count(old) != 1:
        raise RuntimeError("Original pipeline successor predicate differs")
    pipeline = pipeline.replace(
        old,
        m.t("r.canonical_receipt", "assessment_scope")
        + " IN ('retired_trace_capsule_detail','"
        + SCOPE
        + "')",
        1,
    )
    replace_guard(m, "aris_pipeline_batches_immutable", "pipeline_batches_no_delete", pipeline)


def downgrade():
    m = load("0089_trace_capsule_details")
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {WORK}")):
        raise RuntimeError("Nonresident source retirement requires forward repair")
    for function, trigger in (
        ("aris_trace_retirement_immutable", "trace_retirement_no_update"),
        ("aris_pipeline_batches_immutable", "pipeline_batches_no_delete"),
    ):
        source = op.get_bind().scalar(
            sa.text(f"SELECT definition FROM {SOURCES} WHERE guard_name=:name"), {"name": function}
        )
        if source is None:
            raise RuntimeError("Original source guard definition is missing")
        replace_guard(m, function, trigger, source)
    op.drop_table(WORK)
    op.drop_table(SOURCES)
    if m.pg():
        for label in (
            "empty_insert",
            "empty_update",
            "empty_sources_update",
            "immutable_empty_work",
            "immutable_empty_sources",
        ):
            op.execute("DROP FUNCTION aris_trace_capsule_" + label + "()")
