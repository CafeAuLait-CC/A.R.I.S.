"""Allow genuine fixed-day builds to supersede completed auxiliary journals."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0098"
down_revision = "0097"
branch_labels = None
depends_on = None


def original():
    spec = spec_from_file_location(
        "coverage_day_95_authority", Path(__file__).with_name("0095_closed_coverage_days.py")
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def source_binding(m):
    p, raw = "p.canonical_provenance", "NEW.canonical_seal"
    return " AND ".join(
        (
            m.t(p, "consolidated_source.stream_id") + "=s.id",
            m.t(p, "consolidated_source.stream_fingerprint") + "=s.fingerprint",
            m.t(p, "consolidated_source.position_fingerprint")
            + "="
            + m.t(raw, "state.position.fingerprint"),
        )
    )


def fixed_binding(m):
    p, b, raw = "p.canonical_provenance", "b.canonical_plan", "NEW.canonical_seal"
    conditions = [
        m.t(p, "consolidated_source.stream_id") + " IS NULL",
        "b.id=" + m.t("d.canonical_request", "build_plan_id"),
        "b.node_id=s.node_id AND z.node_id=s.node_id",
        "z.plan_id=b.id AND z.plan_fingerprint=b.fingerprint",
        "z.snapshot_id=p.snapshot_id AND z.snapshot_fingerprint=" + m.t(p, "snapshot_fingerprint"),
        "z.through_revision=CAST(" + m.t(b, "tail.revision") + " AS BIGINT)",
        "z.first_revision=COALESCE(CAST("
        + m.t(b, "request.prefix_checkpoint.through_revision")
        + " AS BIGINT),0)+1",
        "z.through_revision>=CAST(" + m.t(raw, "state.position.source.revision") + " AS BIGINT)",
        "CAST("
        + m.t(p, "source.highest_committed_seq")
        + " AS BIGINT)>=CAST("
        + m.t(raw, "state.position.source.last_seq")
        + " AS BIGINT)",
        m.stamp(m.t(p, "read_at")) + ">=" + m.stamp(m.t(raw, "state.position.updated_at")),
        m.stamp(m.t(p, "read_at")) + ">=" + m.stamp(m.t(b, "read_at")),
        m.equal(m.j("s.canonical_plan", "request.query"), m.j(p, "query")),
    ]
    for build_path, day_path in (
        ("configuration", "configuration"),
        ("request.query", "query"),
        ("source", "source"),
        ("request.ledger", "ledger"),
        ("identity_revision", "identity_revision"),
        ("request.prefix_checkpoint", "prefix_checkpoint"),
    ):
        conditions.append(m.equal(m.j(b, build_path), m.j(p, day_path)))
    return (
        "EXISTS(SELECT 1 FROM usage_coverage_build_plans b JOIN usage_completed_build_seals z "
        "ON z.plan_id=b.id WHERE " + " AND ".join(conditions) + ")"
    )


def replace_guards(expand):
    m = original()
    old = source_binding(m)
    new = "(" + old + " OR " + fixed_binding(m) + ")"
    find, replacement = (old, new) if expand else (new, old)
    for label in ("insert", "update"):
        name = "coverage_day_" + label
        definition = (
            op.get_bind().scalar(
                sa.text("SELECT pg_get_functiondef(CAST(:fn AS regprocedure))"),
                {"fn": "aris_" + name + "()"},
            )
            if m.pg()
            else op.get_bind().scalar(
                sa.text("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=:name"),
                {"name": name},
            )
        )
        if definition is None or definition.count(find) != 1:
            raise RuntimeError("Original closed-day guard differs; refusing broad replacement")
        if not m.pg():
            op.execute("DROP TRIGGER " + name)
        op.execute(definition.replace(find, replacement, 1))


def upgrade():
    replace_guards(True)


def downgrade():
    m = original()
    # Existing fixed-successor seals cannot be handed to an older reader that
    # requires a direct consolidated input. Keep historical authority intact.
    if op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM usage_coverage_day_retirements w "
            "JOIN usage_day_snapshot_provenance p ON p.snapshot_id=w.snapshot_id WHERE "
            + m.t("p.canonical_provenance", "consolidated_source.stream_id")
            + " IS NULL"
        )
    ):
        raise RuntimeError("Fixed-day successor seals prevent downgrade")
    replace_guards(False)
