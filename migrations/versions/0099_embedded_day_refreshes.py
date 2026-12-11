"""Exit only exact report-embedded refreshes before expiring that report's body."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None


def helpers():
    spec = spec_from_file_location(
        "coverage95_refresh_helpers", Path(__file__).with_name("0095_closed_coverage_days.py")
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refreshes(m, body="w.canonical_snapshot"):
    value = m.j(body, "consolidation.refreshes")
    return (
        f"jsonb_array_elements({value}) selected(value)"
        if m.pg()
        else f"json_each({body},'$.consolidation.refreshes') selected"
    )


def selected(m, alias="f"):
    return (
        "EXISTS(SELECT 1 FROM "
        + refreshes(m)
        + " WHERE "
        + m.t("selected.value", "request.id")
        + f"={alias}.id AND "
        + m.equal(
            "selected.value",
            f"{alias}.canonical_fragment::jsonb" if m.pg() else f"json({alias}.canonical_fragment)",
        )
        + ")"
    )


def expected(m):
    array = m.j("w.canonical_snapshot", "consolidation.refreshes")
    return (
        "COALESCE("
        + (f"jsonb_array_length({array})" if m.pg() else f"json_array_length({array})")
        + ",0)"
    )


def authority(m):
    source = m.t("NEW.canonical_seal", "state.plan.request.expected_configuration_fingerprint")
    gate = m.owns_source_gate().replace(source, "OLD.configuration_fingerprint")
    zone = m.t("r.canonical_request", "timezone")
    keep = m.t("r.canonical_request", "keep_complete_weeks")
    cutoff = (
        f"((date_trunc('week',r.retired_at AT TIME ZONE {zone})-"
        f"CAST({keep} AS BIGINT)*INTERVAL '1 week') AT TIME ZONE {zone})"
        if m.pg()
        else f"aris_week_start(r.retired_at,{zone},{keep})"
    )
    conditions = [
        "w.id=r.snapshot_id AND w.fingerprint=r.snapshot_fingerprint",
        "p.snapshot_id=w.id AND p.fingerprint=r.provenance_fingerprint",
        "work.id=r.work_id AND work.state='running' AND work.stage='details'",
        "work.lease_token=r.lease_token AND work.lease_expires_at>r.retired_at",
        m.t("w.canonical_snapshot", "fingerprint") + "=w.fingerprint",
        "w.node_id=OLD.node_id AND OLD.start_at>=w.start_at AND OLD.end_at<=w.end_at",
        "OLD.created_at<=r.retired_at",
        "CAST(" + keep + " AS BIGINT) BETWEEN 1 AND 52",
        m.stamp("w.end_at") + "<=" + m.stamp(cutoff),
        expected(m) + " BETWEEN 1 AND 128",
        "NOT EXISTS(SELECT 1 FROM usage_coverage_stream_steps s WHERE s.fragment_id=OLD.id)",
        selected(m, "OLD"),
        gate,
    ]
    return (
        "EXISTS(SELECT 1 FROM usage_day_detail_retirements r "
        "JOIN usage_window_snapshots w ON w.id=r.snapshot_id "
        "JOIN usage_day_snapshot_provenance p ON p.snapshot_id=w.id "
        "JOIN usage_week_retention_work work ON work.id=r.work_id WHERE "
        + " AND ".join(conditions)
        + ")"
    )


def definition(m, name, pg_name):
    return (
        op.get_bind().scalar(
            sa.text("SELECT pg_get_functiondef(CAST(:fn AS regprocedure))"), {"fn": pg_name + "()"}
        )
        if m.pg()
        else op.get_bind().scalar(
            sa.text("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=:name"),
            {"name": name},
        )
    )


def replace(m, name, pg_name, find, sub):
    raw = definition(m, name, pg_name)
    if raw is None or raw.count(find) != 1:
        raise RuntimeError("Original day refresh guard differs; refusing broad replacement")
    if not m.pg():
        op.execute("DROP TRIGGER " + name)
    op.execute(raw.replace(find, sub, 1))


def apply_prefix(m):
    # Start with <=128 exact original IDs. Never scan the lifetime fragment
    # table for each saved report, including the common zero-refresh case.
    id = m.t("selected.value", "request.id")
    join = (
        " JOIN LATERAL (SELECT f.id,f.canonical_fragment FROM usage_coverage_fragments f "
        f"WHERE f.id={id} OFFSET 0) f ON TRUE "
        if m.pg()
        else f" JOIN usage_coverage_fragments f ON f.id={id} "
    )
    equal = m.equal(
        "selected.value", "f.canonical_fragment::jsonb" if m.pg() else "json(f.canonical_fragment)"
    )
    match = "SELECT count(DISTINCT f.id) FROM " + refreshes(m) + join + " WHERE " + equal
    check = (
        "SELECT 1 FROM usage_window_snapshots w WHERE w.id=NEW.snapshot_id AND "
        + expected(m)
        + " BETWEEN 0 AND 128 AND ("
        + match
        + ")="
        + expected(m)
    )
    delete = (
        "DELETE FROM usage_coverage_fragments WHERE id IN (SELECT f.id FROM "
        "usage_window_snapshots w CROSS JOIN "
        + refreshes(m)
        + join
        + "WHERE w.id=NEW.snapshot_id AND "
        + equal
        + "); "
    )
    remaining = (
        "SELECT 1 FROM usage_window_snapshots w CROSS JOIN "
        + refreshes(m)
        + join
        + "WHERE w.id=NEW.snapshot_id AND "
        + equal
    )
    if m.pg():
        return (
            "IF NOT EXISTS(" + check + ") THEN RAISE EXCEPTION 'original refresh set differs' "
            "USING ERRCODE='23000'; END IF; "
            + delete
            + "IF EXISTS("
            + remaining
            + ") THEN RAISE EXCEPTION 'original refresh removal differs' "
            "USING ERRCODE='23000'; END IF; "
        )
    return (
        "SELECT CASE WHEN NOT EXISTS(" + check + ") THEN RAISE(ABORT,"
        "'original refresh set differs') END; "
        + delete
        + "SELECT CASE WHEN EXISTS("
        + remaining
        + ") THEN RAISE(ABORT,'original refresh removal differs') END; "
    )


def capture_guard(m, install):
    name = "usage_fragments_retired_day_insert"
    if not install:
        op.execute(
            "DROP TRIGGER " + name + " ON usage_coverage_fragments"
            if m.pg()
            else "DROP TRIGGER " + name
        )
        if m.pg():
            op.execute("DROP FUNCTION aris_retired_day_fragment_insert()")
        return
    condition = (
        "EXISTS(SELECT 1 FROM usage_day_detail_retirements d JOIN "
        "usage_day_snapshot_provenance p ON p.snapshot_id=d.snapshot_id JOIN "
        "usage_window_snapshots w ON w.id=p.snapshot_id WHERE w.node_id=NEW.node_id "
        "AND w.start_at<NEW.end_at AND w.end_at>NEW.start_at AND "
        + m.equal(
            m.j("p.canonical_provenance", "configuration"),
            m.j("NEW.canonical_fragment", "fragment.configuration"),
        )
        + ")"
    )
    if m.pg():
        # A repeatable-read capture may have started before the retirement.
        # Lock the original saved row, which retirement actually updates; an
        # obsolete snapshot then raises 40001 instead of recreating old work.
        fence = (
            "PERFORM 1 FROM usage_window_snapshots w JOIN usage_daily_rollups r "
            "ON r.snapshot_id=w.id LEFT JOIN usage_day_snapshot_provenance p "
            "ON p.snapshot_id=w.id WHERE w.node_id=NEW.node_id AND w.owner_id IS NULL "
            "AND "
            + m.t("r.canonical_rollup", "grain")
            + "='day' AND "
            + m.t("r.canonical_rollup", "detail_scope")
            + "='node' AND w.start_at<NEW.end_at "
            "AND w.end_at>NEW.start_at AND COALESCE("
            + m.j("w.canonical_snapshot", "window.configuration")
            + ","
            + m.j("p.canonical_provenance", "configuration")
            + ")="
            + m.j("NEW.canonical_fragment", "fragment.configuration")
            + " FOR SHARE OF w; "
        )
        op.execute(
            "CREATE FUNCTION aris_retired_day_fragment_insert() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN "
            + fence
            + "IF "
            + condition
            + " THEN RAISE EXCEPTION 'coverage day detail expired' USING "
            "ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            "CREATE TRIGGER " + name + " BEFORE INSERT ON usage_coverage_fragments "
            "FOR EACH ROW EXECUTE FUNCTION aris_retired_day_fragment_insert()"
        )
    else:
        op.execute(
            "CREATE TRIGGER " + name + " BEFORE INSERT ON usage_coverage_fragments "
            "WHEN " + condition + " BEGIN SELECT RAISE(ABORT,'coverage day detail expired'); END"
        )


def guards(expand):
    m = helpers()
    old = m.delete_condition(True)
    new = "(" + old + " OR " + authority(m) + ")"
    replace(
        m,
        "coverage_day_fragment_delete",
        "aris_usage_fragment_immutable",
        old if expand else new,
        new if expand else old,
    )
    update = (
        "UPDATE usage_window_snapshots SET canonical_snapshot=NEW.canonical_tombstone "
        "WHERE id=NEW.snapshot_id; "
    )
    prefix = apply_prefix(m)
    replace(
        m,
        "day_detail_apply",
        "aris_day_detail_apply",
        update if expand else prefix + update,
        prefix + update if expand else update,
    )
    capture_guard(m, expand)


def upgrade():
    guards(True)


def downgrade():
    m = helpers()
    if op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM audit_logs a WHERE a.action='lyra.day_detail.retired' AND "
            + m.t("a.changes", "retired_refreshes")
            + " IS NOT NULL"
        )
    ):
        raise RuntimeError("Retired embedded refreshes prevent downgrade")
    guards(False)
