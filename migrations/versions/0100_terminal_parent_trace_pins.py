"""Release only positively attested insufficient parents from retired-body pins."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None


def helpers():
    spec = spec_from_file_location(
        "trace89_terminal_parent_helpers", Path(__file__).with_name("0089_trace_capsule_details.py")
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def iso(m, value):
    """Match the original UTC datetime.isoformat(), including zero microseconds."""
    if m.pg():
        stamp = f"timezone('UTC',{value})"
        return (
            f"(to_char({stamp},'YYYY-MM-DD\"T\"HH24:MI:SS')||CASE "
            f"WHEN to_char({stamp},'US')='000000' THEN '' ELSE '.'||"
            f"to_char({stamp},'US') END||'+00:00')"
        )
    return (
        f"(substr({value},1,10)||'T'||substr({value},12,8)||CASE "
        f"WHEN substr({value},20,7)='.000000' THEN '' ELSE substr({value},20,7) "
        "END||'+00:00')"
    )


def payload(m, p, a, e):
    raw = e + ".payload"
    expected = (
        ("layout_key", p + ".key", "text"),
        ("version", a + ".version", "integer"),
        ("plan_version", p + ".version", "integer"),
        ("failures", a + ".failures", "integer"),
        ("code", a + ".last_error_code", "text"),
        ("available_at", iso(m, a + ".available_at"), "text"),
    )
    if m.pg():
        fields = ",".join("'" + name + "'," + value for name, value, _ in expected)
        return f"{raw}::jsonb=jsonb_build_object({fields},'quota_usage_available',false)"
    return " AND ".join(
        [m.exact_keys(raw, tuple(name for name, _, _ in expected) + ("quota_usage_available",))]
        + [
            f"(json_type({raw},'$.{name}')='{kind}' AND {m.t(raw, name)}={value})"
            for name, value, kind in expected
        ]
        + [f"json_type({raw},'$.quota_usage_available')='false'"]
    )


def terminal_parent(m, p="p"):
    """A bounded remaining plan, exact blocked producer event and whole short parent."""
    a, e, raw = "terminal_attempt", "terminal_event", p + ".canonical_plan"
    interval = m.n(raw, "witness", "parent_run", "intervals")
    duration = m.n(raw, "witness", "parent_run", "observed_microseconds")
    minimum_intervals = m.n(raw, "witness", "formation", "minimum_intervals")
    minimum_seconds = m.n(raw, "witness", "formation", "minimum_duration_seconds")
    conditions = [
        f"{p}.closed",
        f"{p}.planned_windows-{p}.next_window BETWEEN 1 AND 8",
        m.t(raw, "key") + f"={p}.key",
        m.t(raw, "fingerprint") + f"={p}.fingerprint",
        m.t(raw, "event_id") + f"={p}.event_id",
        m.n(raw, "version") + f"={p}.version",
        m.n(raw, "next_window") + f"={p}.next_window",
        m.t(raw, "updated_at") + "=" + iso(m, p + ".updated_at").replace("'+00:00'", "'Z'"),
        m.t(raw, "created_at") + "=" + iso(m, p + ".created_at").replace("'+00:00'", "'Z'"),
        m.t(raw, "witness", "state_at_record") + "='closed'",
        m.t(raw, "witness", "consumer_id") + f"={p}.consumer_id",
        m.n(raw, "witness", "consumer_revision") + f"={p}.record_revision",
        interval + f"={p}.observed_intervals",
        interval + ">=1",
        duration + ">0",
        minimum_intervals + ">=1",
        minimum_seconds + ">=0",
        f"({interval}<{minimum_intervals} OR {duration}<{minimum_seconds}*1000000)",
        f"{a}.key={p}.key AND {a}.blocked",
        f"{a}.observed_plan_version={p}.version",
        f"{a}.updated_at>={p}.updated_at",
        f"{a}.last_error_code='USAGE_NEEDS_REVIEW' AND {a}.failures BETWEEN 1 AND 20",
        f"{e}.actor='system:lyra' AND {e}.event_version=1",
        f"{e}.event_type='lyra.usage.stable_dispatch.blocked'",
        f"{e}.aggregate_type='stable_dispatch_attempt' AND {e}.aggregate_id={p}.key",
        f"{e}.aggregate_version={a}.version AND {e}.causation_id={p}.event_id",
        f"{e}.occurred_at={a}.updated_at AND {e}.recorded_at={a}.updated_at",
        payload(m, p, a, e),
    ]
    return (
        f"EXISTS (SELECT 1 FROM usage_stable_dispatch_states {a} JOIN domain_events {e} "
        f"ON {e}.event_id={a}.event_id WHERE "
        + " AND ".join("(" + c + ")" for c in conditions)
        + ")"
    )


def stable_pin(m, record):
    return (
        "EXISTS (SELECT 1 FROM usage_stable_window_plans p WHERE "
        "p.next_window<p.planned_windows AND "
        + m.t("p.canonical_plan", "latest", "window", "reference", "record_id")
        + f"={record})"
    )


def sealed_day(m):
    """An immutable, exactly bound day seal supersedes its retired tail row."""
    raw = "sealed_day.canonical_seal"
    cursor = ("state", "position", "source")

    def tail(*path):
        return (
            m.t("sealed_prefix.canonical_checkpoint", "proofs", "-1", *path)
            if m.pg()
            else "json_extract(sealed_prefix.canonical_checkpoint,'$.proofs[#-1]."
            + ".".join(path)
            + "')"
        )

    checks = [
        "sealed_day.stream_id=s.id",
        "sealed_day.state IN ('ready','waiting','completed','failed')",
        "sealed_parent.state='completed' AND sealed_parent.stage='done'",
        "sealed_ledger.state='completed'",
        "sealed_ledger.covered_since<=s.start_at AND sealed_ledger.sealed_before>=s.end_at",
        m.t(raw, "fingerprint") + "=sealed_day.fingerprint",
        m.t(raw, "work_id") + "=sealed_day.work_id",
        m.t(raw, "work_fingerprint") + "=sealed_parent.fingerprint",
        m.t(raw, "closed_receipt_fingerprint") + "=sealed_ledger.receipt_fingerprint",
        m.t(raw, "snapshot_id") + "=sealed_day.snapshot_id",
        m.t(raw, "source_prefix", "id") + "=sealed_prefix.id",
        m.t(raw, "source_prefix", "fingerprint") + "=sealed_prefix.fingerprint",
        m.t(raw, "source_prefix", "configuration_fingerprint")
        + "=sealed_prefix.configuration_fingerprint",
        m.t(raw, "state", "plan", "request", "id") + "=s.id",
        m.t(raw, "state", "plan", "fingerprint") + "=s.fingerprint",
        m.n(raw, "state", "position", "revision") + "=s.revision",
        m.t(raw, "state", "position", "last_step", "id") + "=s.last_step_id",
        m.instant(m.t(raw, "state", "position", "covered_until")) + "=" + m.instant("s.end_at"),
        m.instant(m.t(raw, "state", "position", "updated_at"))
        + "<"
        + m.instant(m.t(raw, "before")),
        "sealed_prefix.consumer_id=s.consumer_id",
        m.t(raw, "scope", "source", "node_id") + "=s.node_id",
        m.same(
            m.j(raw, "state", "plan", "configuration", "trace"),
            m.j("sealed_prefix.canonical_checkpoint", "configuration"),
        ),
        m.n(raw, *cursor, "revision") + "=sealed_prefix.through_revision",
        m.t(raw, *cursor, "id") + "=" + tail("request", "id"),
        m.t(raw, *cursor, "fingerprint") + "=" + tail("fingerprint"),
        m.n(raw, *cursor, "last_seq") + "=CAST(" + tail("last_seq") + " AS BIGINT)",
    ]
    rebuild = ("state", "position", "requires_rebuild")
    checks.append(
        m.j(raw, *rebuild) + "='false'::jsonb"
        if m.pg()
        else "json_type(" + raw + ",'$." + ".".join(rebuild) + "')='false'"
    )
    return (
        "EXISTS (SELECT 1 FROM usage_coverage_day_retirements sealed_day "
        "JOIN usage_source_prefix_checkpoints sealed_prefix ON "
        "sealed_prefix.id=sealed_day.prefix_id "
        "JOIN usage_week_retention_work sealed_parent ON sealed_parent.id=sealed_day.work_id "
        "JOIN usage_closed_ledger_work sealed_ledger ON "
        "sealed_ledger.work_id=sealed_day.work_id WHERE "
        + " AND ".join("(" + check + ")" for check in checks)
        + ")"
    )


def replace_guards(expand):
    m = helpers()
    for function, trigger, record in (
        ("aris_trace_retirement_immutable", "trace_retirement_no_update", "OLD.record_id"),
        ("aris_pipeline_batches_immutable", "pipeline_batches_no_delete", "OLD.id"),
    ):
        old = stable_pin(m, record)
        new = old[:-1] + " AND NOT COALESCE((" + terminal_parent(m) + "),false))"
        definition = (
            op.get_bind().scalar(
                sa.text("SELECT pg_get_functiondef(CAST(:fn AS regprocedure))"),
                {"fn": function + "()"},
            )
            if m.pg()
            else op.get_bind().scalar(
                sa.text("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=:name"),
                {"name": trigger},
            )
        )
        stream_join = "original.consumer_id=s.consumer_id LEFT JOIN usage_coverage_stream_steps k "
        sealed_join = (
            "original.consumer_id=s.consumer_id AND NOT COALESCE(("
            + sealed_day(m)
            + "),false) LEFT JOIN usage_coverage_stream_steps k "
        )
        for previous, updated in ((old, new), (stream_join, sealed_join)):
            find, replacement = (previous, updated) if expand else (updated, previous)
            if definition is None or definition.count(find) != 1:
                raise RuntimeError(
                    "Original retired-body source pin differs; refusing broad replacement"
                )
            definition = definition.replace(find, replacement, 1)
        if not m.pg():
            op.execute("DROP TRIGGER " + trigger)
        op.execute(definition)


def upgrade():
    replace_guards(True)


def downgrade():
    m = helpers()
    # This combination was impossible under the original pin. Retain evidence
    # of an actual release even if its dispatch attempt has since changed.
    if op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM usage_stable_window_plans p JOIN usage_trace_retirements r "
            "ON r.record_id="
            + m.t("p.canonical_plan", "latest", "window", "reference", "record_id")
            + " WHERE p.next_window<p.planned_windows AND "
            + m.t("r.canonical_receipt", "assessment_scope")
            + "='retired_trace_capsule_detail'"
        )
    ):
        raise RuntimeError("Terminal parent source exits prevent downgrade")
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM usage_coverage_day_retirements d "
            "JOIN usage_coverage_streams s ON s.id=d.stream_id "
            "JOIN usage_trace_records original ON original.consumer_id=s.consumer_id "
            "JOIN usage_trace_retirements r ON r.record_id=original.id WHERE "
            + m.t("r.canonical_receipt", "assessment_scope")
            + "='retired_trace_capsule_detail' AND NOT EXISTS(SELECT 1 FROM "
            "usage_coverage_stream_steps k WHERE k.id=s.last_step_id))"
        )
    ):
        raise RuntimeError("Sealed coverage source exits prevent downgrade")
    replace_guards(False)
