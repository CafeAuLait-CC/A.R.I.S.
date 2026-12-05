"""Replace expired per-gap daily evidence with explicit immutable day aggregates."""

import sqlalchemy as sa
from alembic import op

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None
TABLE = "usage_daily_aggregate_retirements"
PROGRESS = "usage_daily_aggregate_work"
ORIGINAL = "usage_daily_rollups"
WORK = "usage_week_retention_work"
DETAIL = "usage_day_detail_retirements"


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


def same(left, right):
    return f"{left} IS NOT DISTINCT FROM {right}" if pg() else f"{left} IS {right}"


def size(value):
    return f"octet_length({value})" if pg() else f"length(CAST({value} AS BLOB))"


def instant(value):
    return f"({value})::timestamptz" if pg() else epochs(value)


def array(value):
    return f"jsonb_array_length({value})" if pg() else f"json_array_length({value})"


def exact_keys(value, keys):
    names = ",".join("'" + key + "'" for key in keys)
    if pg():
        kind = f"jsonb_typeof(({value})::jsonb)='object'"
        safe = f"CASE WHEN {kind} THEN ({value})::jsonb ELSE '{{}}'::jsonb END"
        source = f"jsonb_object_keys({safe}) AS object_keys(key)"
    else:
        kind = f"json_type({value})='object'"
        safe = f"CASE WHEN {kind} THEN {value} ELSE '{{}}' END"
        source = f"json_each({safe})"
    return (
        f"({kind} AND NOT EXISTS (SELECT 1 FROM {source} WHERE key NOT IN ({names})) "
        f"AND (SELECT count(*) FROM {source})={len(keys)})"
    )


def epochs(value):
    if pg():
        return f"(extract(epoch FROM ({value})::timestamptz)*1000000)::bigint"
    # No floating point Julian-day subtraction: retain exact fractional seconds.
    zone = (
        f"CASE WHEN substr({value},-1)='Z' THEN 'Z' "
        f"WHEN substr({value},-6,1) IN ('+','-') AND substr({value},-3,1)=':' "
        f"THEN substr({value},-6) ELSE 'Z' END"
    )
    seconds = f"CAST(strftime('%s',substr({value},1,19)||({zone})) AS BIGINT)*1000000"
    fraction = (
        f"CASE WHEN substr({value},20,1)='.' THEN CAST(substr({value},21,6) AS BIGINT) ELSE 0 END"
    )
    return f"(({seconds})+({fraction}))"


def scope_binding(scope, work="w"):
    return " AND ".join(
        [
            f"{t(scope, 'plan_id')}={work}.plan_id",
            same(
                j(scope, "definition_fingerprint"),
                j(work + ".canonical_request", "definition_fingerprint"),
            ),
            same(j(scope, "source"), j(work + ".canonical_request", "source")),
            f"{n(scope, 'keep_complete_weeks')} BETWEEN 1 AND 52",
        ]
    )


def gap_totals(original, successor):
    old = j(original, "daily_session", "retained_gaps")
    new = j(successor, "daily_session", "retained_totals")
    relation = "jsonb_array_elements" if pg() else "json_each"
    item, total = "original_gap.value", "aggregate_gap.value"
    owner, gpu = t(item, "owner_id"), t(item, "gpu_uuid")
    target_owner, target_gpu = t(total, "owner_id"), t(total, "gpu_uuid")
    amount = f"{epochs(t(item, 'end_at'))}-{epochs(t(item, 'start_at'))}"
    source = (
        f"SELECT {owner} owner,{gpu} gpu,SUM({amount}) amount "
        f"FROM {relation}({old}) AS original_gap "
        f"GROUP BY {owner},{gpu}"
    )
    target = (
        f"SELECT {target_owner} owner,{target_gpu} gpu,{n(total, 'microseconds')} amount "
        f"FROM {relation}({new}) AS aggregate_gap"
    )
    return (
        f"NOT EXISTS ({source} EXCEPT {target}) AND NOT EXISTS ({target} EXCEPT {source}) "
        f"AND {array(new)}=(SELECT count(*) FROM (SELECT {target_owner},{target_gpu} "
        f"FROM {relation}({new}) AS aggregate_gap GROUP BY {target_owner},{target_gpu}) uniq)"
        f" AND NOT EXISTS (SELECT 1 FROM {relation}({new}) AS aggregate_gap WHERE NOT "
        + exact_keys(total, ("owner_id", "gpu_uuid", "microseconds"))
        + ")"
    )


def session_binding(original, successor):
    old, new = j(original, "daily_session"), j(successor, "daily_session")
    missing = f"({old} IS NULL OR {old}='null'::jsonb)" if pg() else f"{old} IS NULL"
    empty = f"({new} IS NULL OR {new}='null'::jsonb)" if pg() else f"{new} IS NULL"
    fields = (
        "start_at",
        "end_at",
        "rule",
        "adjacent_context_loaded",
        "history_fingerprint",
        "evidence_fingerprint",
        "recorded_microseconds",
        "unverified_gap_microseconds",
    )
    checks = [
        same(j(original, "daily_session", field), j(successor, "daily_session", field))
        for field in fields
    ]
    false = "'false'" if pg() else "0"
    checks += [
        exact_keys(new, ("assessment_scope", *fields, "retained_totals", "evidence_state")),
        f"{t(successor, 'daily_session', 'assessment_scope')}='daily_session_aggregate'",
        f"{t(successor, 'daily_session', 'evidence_state')}=CASE WHEN "
        f"{n(original, 'daily_session', 'unverified_gap_microseconds')}>0 OR "
        f"{t(original, 'daily_session', 'adjacent_context_loaded')}={false} "
        "THEN 'partial' ELSE 'assessed' END",
        gap_totals(original, successor),
    ]
    return f"(({missing} AND {empty}) OR (NOT {missing} AND " + " AND ".join(checks) + "))"


def eligible_binding(receipt):
    if pg():
        due = (
            f"((w.week::date + ({n('p.canonical_scope', 'keep_complete_weeks')}+1)*"
            "INTERVAL '1 week')::timestamp AT TIME ZONE "
            f"{t('p.canonical_scope', 'timezone')})"
        )
        return f"{instant(t(receipt, 'eligible_at'))}={due}"
    return (
        f"substr({t(receipt, 'eligible_at')},1,10)=date(w.week,'+'||"
        f"(({n('p.canonical_scope', 'keep_complete_weeks')}+1)*7)||' days') "
        f"AND substr({t(receipt, 'eligible_at')},12,8)='00:00:00'"
    )


def receipt_binding():
    original, aggregate, receipt, marker = (
        "d.canonical_rollup",
        "NEW.canonical_aggregate",
        "NEW.canonical_receipt",
        "NEW.canonical_tombstone",
    )
    checks = [
        exact_keys(
            aggregate,
            (
                "assessment_scope",
                "source_summary_fingerprint",
                "grain",
                "query",
                "detail_scope",
                "bucket_coverage",
                "snapshot_id",
                "snapshot_fingerprint",
                "view_fingerprint",
                "source_prefix_complete",
                "coverage",
                "recorded_microseconds",
                "verified_usage_microseconds",
                "total_usage_microseconds",
                "buckets",
                "daily_session",
                "fingerprint",
            ),
        ),
        exact_keys(
            receipt,
            (
                "assessment_scope",
                "snapshot_id",
                "work_id",
                "work_fingerprint",
                "scope_fingerprint",
                "source_summary_fingerprint",
                "snapshot_fingerprint",
                "day_retirement_fingerprint",
                "aggregate_fingerprint",
                "original_body_bytes",
                "aggregate_body_bytes",
                "eligible_at",
                "retired_at",
                "fingerprint",
            ),
        ),
        exact_keys(
            marker,
            (
                "assessment_scope",
                "snapshot_id",
                "source_summary_fingerprint",
                "aggregate_fingerprint",
                "retirement_fingerprint",
            ),
        ),
        "d.snapshot_id=NEW.snapshot_id",
        "d.fingerprint=NEW.source_summary_fingerprint",
        "h.snapshot_id=d.snapshot_id",
        "h.work_id=NEW.work_id",
        "h.rollup_fingerprint=d.fingerprint",
        "h.snapshot_fingerprint=d.snapshot_fingerprint",
        "h.retired_at<=NEW.retired_at",
        "w.id=NEW.work_id",
        "w.state='completed'",
        "w.stage='done'",
        f"{n('w.canonical_detail', 'proof_day_index')}=7",
        "p.work_id=w.id",
        "p.state IN ('ready','waiting')",
        "p.available_at<=NEW.retired_at",
        scope_binding("p.canonical_scope"),
        same(j("p.canonical_scope", "timezone"), j(original, "query", "timezone")),
        same(j("p.canonical_scope", "source", "node_id"), j(original, "query", "node_id")),
        f"{t(original, 'assessment_scope')}='saved_coverage_rollup'",
        f"{t(original, 'fingerprint')}=d.fingerprint",
        f"{t(original, 'grain')}='day'",
        f"{t(original, 'detail_scope')}='node'",
        f"{t(original, 'bucket_coverage')}='node_cells'",
        f"{t(original, 'query', 'owner_id')} IS NULL",
        f"{array(j(original, 'buckets'))}=1",
        f"{size(original)}=NEW.original_body_bytes",
        f"{t(aggregate, 'assessment_scope')}='daily_aggregate_successor'",
        f"{t(aggregate, 'source_summary_fingerprint')}=d.fingerprint",
        f"{t(aggregate, 'fingerprint')}=NEW.aggregate_fingerprint",
        f"{t(aggregate, 'query', 'node_id')}=d.node_id",
        f"{t(receipt, 'assessment_scope')}='retired_daily_rollup_detail'",
        f"{t(receipt, 'snapshot_id')}=NEW.snapshot_id",
        f"{t(receipt, 'work_id')}=NEW.work_id",
        f"{t(receipt, 'work_fingerprint')}=w.fingerprint",
        f"{t(receipt, 'scope_fingerprint')}=p.scope_fingerprint",
        f"{t(receipt, 'source_summary_fingerprint')}=d.fingerprint",
        f"{t(receipt, 'snapshot_fingerprint')}=d.snapshot_fingerprint",
        f"{t(receipt, 'day_retirement_fingerprint')}=h.fingerprint",
        f"{t(receipt, 'aggregate_fingerprint')}=NEW.aggregate_fingerprint",
        f"{t(receipt, 'fingerprint')}=NEW.fingerprint",
        f"{n(receipt, 'original_body_bytes')}=NEW.original_body_bytes",
        f"{n(receipt, 'aggregate_body_bytes')}={size(aggregate)}",
        f"{instant(t(receipt, 'retired_at'))}={instant('NEW.retired_at')}",
        f"{instant(t(receipt, 'retired_at'))}>={instant(t(receipt, 'eligible_at'))}",
        eligible_binding(receipt),
        f"{t(marker, 'assessment_scope')}='retired_daily_rollup_detail'",
        f"{t(marker, 'snapshot_id')}=NEW.snapshot_id",
        f"{t(marker, 'source_summary_fingerprint')}=d.fingerprint",
        f"{t(marker, 'aggregate_fingerprint')}=NEW.aggregate_fingerprint",
        f"{t(marker, 'retirement_fingerprint')}=NEW.fingerprint",
        session_binding(original, aggregate),
    ]
    for field in (
        "grain",
        "query",
        "detail_scope",
        "bucket_coverage",
        "snapshot_id",
        "snapshot_fingerprint",
        "view_fingerprint",
        "source_prefix_complete",
        "coverage",
        "recorded_microseconds",
        "verified_usage_microseconds",
        "total_usage_microseconds",
        "buckets",
    ):
        checks.append(same(j(original, field), j(aggregate, field)))
    return (
        f"SELECT 1 FROM {ORIGINAL} d JOIN {DETAIL} h ON h.snapshot_id=d.snapshot_id "
        f"JOIN {WORK} w ON w.id=h.work_id JOIN {PROGRESS} p ON p.work_id=w.id WHERE "
        + " AND ".join(checks)
    )


def original_guard(enabled):
    equal = " AND ".join(
        same("NEW." + key, "OLD." + key)
        for key in ("snapshot_id", "node_id", "snapshot_fingerprint", "fingerprint")
    )
    allowed = (
        equal + f" AND {t('OLD.canonical_rollup', 'assessment_scope')}='saved_coverage_rollup' "
        f"AND EXISTS (SELECT 1 FROM {TABLE} r WHERE r.snapshot_id=OLD.snapshot_id "
        "AND r.source_summary_fingerprint=OLD.fingerprint "
        f"AND r.original_body_bytes={size('OLD.canonical_rollup')} "
        "AND r.canonical_tombstone=NEW.canonical_rollup)"
    )
    if pg():
        op.execute(f"DROP TRIGGER daily_rollup_immutable ON {ORIGINAL}")
        if enabled:
            op.execute(
                "CREATE FUNCTION aris_daily_aggregate_update() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                f"IF TG_OP='UPDATE' AND {allowed} THEN RETURN NEW; END IF; "
                "RAISE EXCEPTION 'daily usage rollups are immutable' "
                "USING ERRCODE='23000'; END $$"
            )
        function = "aris_daily_aggregate_update" if enabled else "aris_daily_rollup_immutable"
        op.execute(
            f"CREATE TRIGGER daily_rollup_immutable BEFORE UPDATE OR DELETE ON {ORIGINAL} "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    else:
        op.execute("DROP TRIGGER daily_rollup_update")
        op.execute(
            f"CREATE TRIGGER daily_rollup_update BEFORE UPDATE ON {ORIGINAL} "
            + (f"WHEN NOT ({allowed}) " if enabled else "")
            + "BEGIN SELECT RAISE(ABORT,'daily usage rollups are immutable'); END"
        )


def immutable(table):
    if pg():
        op.execute(
            f"CREATE FUNCTION aris_{table}_immutable() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION "
            "'day aggregate history is immutable' USING ERRCODE='23000'; END $$"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_immutable BEFORE UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION aris_{table}_immutable()"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_no_truncate BEFORE TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION aris_{table}_immutable()"
        )
    else:
        for action in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER daily_aggregate_no_{action.lower()} BEFORE {action} ON {table} "
                "BEGIN SELECT RAISE(ABORT,'day aggregate history is immutable'); END"
            )


def upgrade():
    op.create_table(
        PROGRESS,
        sa.Column("work_id", sa.String(36), sa.ForeignKey(WORK + ".id"), primary_key=True),
        sa.Column("scope_fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_scope", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failures", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("retired_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("net_removed_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.CheckConstraint(
            "state IN ('ready','waiting','completed','failed') AND failures>=0 AND failures<=3 "
            "AND retired_count>=0 AND length(scope_fingerprint)=64 AND updated_at>=created_at "
            "AND ((state IN ('waiting','failed') AND reason IS NOT NULL) OR "
            "(state IN ('ready','completed') AND reason IS NULL)) AND ((state IN "
            "('ready','waiting') AND available_at IS NOT NULL) OR "
            "(state IN ('completed','failed') AND available_at IS NULL))",
            name="ck_daily_aggregate_work_state",
        ),
    )
    op.create_index("ix_daily_aggregate_work_due", PROGRESS, ["state", "available_at"])
    op.create_table(
        TABLE,
        sa.Column(
            "snapshot_id", sa.String(36), sa.ForeignKey(ORIGINAL + ".snapshot_id"), primary_key=True
        ),
        sa.Column("work_id", sa.String(36), sa.ForeignKey(WORK + ".id"), nullable=False),
        sa.Column("source_summary_fingerprint", sa.String(64), nullable=False),
        sa.Column("aggregate_fingerprint", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("original_body_bytes", sa.BigInteger(), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("canonical_aggregate", sa.Text(), nullable=False),
        sa.Column("canonical_receipt", sa.Text(), nullable=False),
        sa.Column("canonical_tombstone", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "length(source_summary_fingerprint)=64 AND length(aggregate_fingerprint)=64 AND "
            "length(fingerprint)=64 AND original_body_bytes>0 AND length(canonical_aggregate)>0 "
            "AND length(canonical_aggregate)<=262144 AND length(canonical_receipt)>0 AND "
            "length(canonical_receipt)<=4096 AND length(canonical_tombstone)>0 AND "
            "length(canonical_tombstone)<=1024",
            name="ck_daily_aggregate_retirement_content",
        ),
    )
    immutable(TABLE)
    protected = " OR ".join(
        "NEW." + key + " IS DISTINCT FROM OLD." + key
        if pg()
        else "NEW." + key + " IS NOT OLD." + key
        for key in ("work_id", "scope_fingerprint", "canonical_scope", "created_at")
    )
    source = (
        f"SELECT 1 FROM {WORK} w WHERE w.id=NEW.work_id AND w.state='completed' "
        f"AND w.stage='done' AND {scope_binding('NEW.canonical_scope')} AND "
        + exact_keys(
            "NEW.canonical_scope",
            ("plan_id", "definition_fingerprint", "source", "timezone", "keep_complete_weeks"),
        )
    )
    if pg():
        op.execute(
            "CREATE FUNCTION aris_daily_aggregate_progress_guard() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP='INSERT' THEN "
            f"IF EXISTS ({source}) THEN RETURN NEW; END IF; ELSIF TG_OP='UPDATE' THEN "
            f"IF OLD.state<>'completed' AND NOT ({protected}) THEN RETURN NEW; END IF; END IF; "
            "RAISE EXCEPTION 'daily aggregate work scope is immutable' "
            "USING ERRCODE='23000'; END $$"
        )
        op.execute(
            "CREATE TRIGGER daily_aggregate_progress BEFORE INSERT OR UPDATE OR DELETE ON "
            f"{PROGRESS} FOR EACH ROW EXECUTE FUNCTION aris_daily_aggregate_progress_guard()"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_progress_truncate BEFORE TRUNCATE ON {PROGRESS} "
            "FOR EACH STATEMENT EXECUTE FUNCTION aris_daily_aggregate_progress_guard()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER daily_aggregate_progress_insert BEFORE INSERT ON {PROGRESS} "
            f"WHEN NOT EXISTS ({source}) "
            "BEGIN SELECT RAISE(ABORT,'daily aggregate work scope differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_progress_update BEFORE UPDATE ON {PROGRESS} "
            f"WHEN OLD.state='completed' OR ({protected}) "
            "BEGIN SELECT RAISE(ABORT,'daily aggregate work scope is immutable'); END"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_progress_delete BEFORE DELETE ON {PROGRESS} "
            "BEGIN SELECT RAISE(ABORT,'daily aggregate work is retained'); END"
        )
    original_guard(True)
    query = receipt_binding()
    if pg():
        op.execute(
            "CREATE FUNCTION aris_daily_aggregate_insert() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN IF NOT EXISTS ({query}) THEN RAISE EXCEPTION "
            "'daily aggregate source differs' USING ERRCODE='23000'; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_insert BEFORE INSERT ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_daily_aggregate_insert()"
        )
        op.execute(
            "CREATE FUNCTION aris_daily_aggregate_apply() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN UPDATE {ORIGINAL} SET canonical_rollup=NEW.canonical_tombstone "
            "WHERE snapshot_id=NEW.snapshot_id; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_apply AFTER INSERT ON {TABLE} "
            "FOR EACH ROW EXECUTE FUNCTION aris_daily_aggregate_apply()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER daily_aggregate_insert BEFORE INSERT ON {TABLE} "
            f"WHEN NOT EXISTS ({query}) "
            "BEGIN SELECT RAISE(ABORT,'daily aggregate source differs'); END"
        )
        op.execute(
            f"CREATE TRIGGER daily_aggregate_apply AFTER INSERT ON {TABLE} BEGIN UPDATE "
            f"{ORIGINAL} SET canonical_rollup=NEW.canonical_tombstone "
            "WHERE snapshot_id=NEW.snapshot_id; END"
        )


def downgrade():
    if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}")):
        raise RuntimeError(
            "Daily aggregate history prevents downgrade; keep new readers and repair forward"
        )
    original_guard(False)
    op.drop_table(TABLE)
    op.drop_table(PROGRESS)
    if pg():
        for name in (
            "aris_daily_aggregate_insert",
            "aris_daily_aggregate_apply",
            "aris_daily_aggregate_update",
            f"aris_{TABLE}_immutable",
            "aris_daily_aggregate_progress_guard",
        ):
            op.execute(f"DROP FUNCTION {name}()")
