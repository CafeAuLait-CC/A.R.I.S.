"""Close verified old ledger prefixes without retaining per-entry detail."""

import hashlib
import re

import sqlalchemy as sa
from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None
WORK = "usage_closed_ledger_work"
BOUNDARY = "usage_closed_ledger_boundaries"
AUTH = "usage_closed_ledger_deletions"
GUARD = "usage_closed_ledger_guard"
SOURCES = "usage_closed_ledger_trigger_sources"
KEYS = {
    "usage_ledger_entry_retirements": "entry_id",
    "usage_ledger_operation_retirements": "operation_id",
    "usage_acceptance_retirements": "key",
    "usage_derivation_retirements": "derivation_id",
    "usage_recording_jobs": "id",
    "usage_run_recordings": "id",
    "usage_recording_receipt_order": "receipt_id",
    "usage_stable_recording_links": "operation_id",
    "usage_stable_window_acceptances": "key",
    "usage_stable_dispatch_states": "key",
    "usage_stable_window_plans": "key",
    "usage_derivations": "id",
    "usage_ledger_claims": "entry_id",
    "usage_ledger_segments": "id",
    "usage_ledger_entries": "id",
    "usage_ledger_operations": "id",
}


def pg():
    return op.get_bind().dialect.name == "postgresql"


def text(value, *path):
    return (
        f"({value}::jsonb#>>'{{{','.join(path)}}}')"
        if pg()
        else f"json_extract({value},'$.{'.'.join(path)}')"
    )


def json_value(value, *path):
    return (
        f"({value}::jsonb#>'{{{','.join(path)}}}')"
        if pg()
        else f"json_extract({value},'$.{'.'.join(path)}')"
    )


def array_rows(value, alias):
    return (
        f"jsonb_array_elements({value}) {alias}(value)" if pg() else f"json_each({value}) {alias}"
    )


def array_count(value):
    return f"jsonb_array_length({value})" if pg() else f"json_array_length({value})"


def integer(value, *path):
    return f"CAST({text(value, *path)} AS BIGINT)"


def same(a, b):
    return f"{a} IS NOT DISTINCT FROM {b}" if pg() else f"{a} IS {b}"


def allowed_delete(name, key):
    fingerprints = {
        "usage_ledger_entries": "fingerprint",
        "usage_ledger_segments": "fingerprint",
        "usage_ledger_operations": "result_fingerprint",
        "usage_recording_jobs": "request_fingerprint",
        "usage_run_recordings": "fingerprint",
        "usage_derivations": "result_fingerprint",
        "usage_stable_window_acceptances": "fingerprint",
        "usage_stable_window_plans": "fingerprint",
        "usage_ledger_entry_retirements": "fingerprint",
        "usage_ledger_operation_retirements": "fingerprint",
        "usage_derivation_retirements": "fingerprint",
        "usage_acceptance_retirements": "fingerprint",
    }
    original = fingerprints.get(name)
    return (
        f"EXISTS (SELECT 1 FROM {AUTH} a JOIN {WORK} w ON w.work_id=a.work_id "
        f"WHERE a.table_name='{name}' AND a.row_id=OLD.\"{key}\" "
        "AND w.state='running' AND w.transient_guard=1"
        + (f" AND a.fingerprint=OLD.{original}" if original else "")
        + ")"
    )


def marker_update():
    fixed = " AND ".join(
        same("NEW." + key, "OLD." + key)
        for key in (
            "id",
            "event_id",
            "node_id",
            "configuration_fingerprint",
            "first_revision",
            "last_revision",
            "minimum_start",
            "maximum_end",
            "fingerprint",
            "created_at",
        )
    )
    return (
        f"({fixed}) AND NEW.previous_id IS NULL AND NEW.tail_entry_id IS NULL AND "
        f"EXISTS (SELECT 1 FROM {BOUNDARY} b JOIN {WORK} w ON w.work_id=b.work_id "
        "WHERE b.segment_id=OLD.id AND b.node_id=OLD.node_id AND "
        "b.revision=OLD.last_revision AND w.state='running' AND w.transient_guard=1 "
        "AND NEW.canonical_segment=b.canonical_marker)"
    )


def snapshot_guards():
    bind = op.get_bind()
    for name in KEYS:
        if pg():
            rows = (
                bind.execute(
                    sa.text(
                        "SELECT t.tgname,pg_get_triggerdef(t.oid) AS definition,p.prosrc "
                        "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
                        "JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_proc p ON "
                        "p.oid=t.tgfoid "
                        "WHERE n.nspname=current_schema() AND c.relname=:name AND NOT "
                        "t.tgisinternal "
                        "AND ((t.tgtype & 8)<>0 OR (:name='usage_ledger_segments' AND "
                        "(t.tgtype & 16)<>0))"
                    ),
                    {"name": name},
                )
                .mappings()
                .all()
            )
        else:
            rows = (
                bind.execute(
                    sa.text(
                        "SELECT name AS tgname,sql AS definition,NULL AS prosrc FROM sqlite_master "
                        "WHERE type='trigger' AND tbl_name=:name AND "
                        "(upper(sql) LIKE '%BEFORE DELETE%' OR "
                        "(:name='usage_ledger_segments' AND upper(sql) LIKE '%BEFORE UPDATE%'))"
                    ),
                    {"name": name},
                )
                .mappings()
                .all()
            )
        for row in rows:
            wrapper = (
                "aris_closed_" + hashlib.sha256((name + row["tgname"]).encode()).hexdigest()[:20]
                if pg()
                else None
            )
            bind.execute(
                sa.text(
                    f"INSERT INTO "
                    f"{SOURCES}(table_name,trigger_name,canonical_definition,wrapper_name) "
                    "VALUES(:table,:trigger,:definition,:wrapper)"
                ),
                {
                    "table": name,
                    "trigger": row["tgname"],
                    "definition": row["definition"],
                    "wrapper": wrapper,
                },
            )
            if pg():
                permit = f"TG_OP='DELETE' AND ({allowed_delete(name, KEYS[name])})"
                if name == "usage_ledger_segments":
                    permit = f"({permit}) OR (TG_OP='UPDATE' AND ({marker_update()}))"
                original = row["prosrc"].strip().rstrip(";") + ";"
                op.execute(
                    f'CREATE FUNCTION "{wrapper}"() RETURNS trigger LANGUAGE plpgsql AS $closed$ '
                    f"BEGIN IF {permit} THEN IF TG_OP='DELETE' THEN RETURN OLD; "
                    f"ELSE RETURN NEW; END IF; END IF; {original} END; $closed$"
                )


def install_guards():
    rows = op.get_bind().execute(sa.text(f"SELECT * FROM {SOURCES}")).mappings().all()
    for row in rows:
        name, trigger, definition = (
            row["table_name"],
            row["trigger_name"],
            row["canonical_definition"],
        )
        op.execute(f'DROP TRIGGER IF EXISTS "{trigger}"' + (f' ON "{name}"' if pg() else ""))
        if pg():
            replacement = re.sub(
                r"EXECUTE (?:FUNCTION|PROCEDURE) [^(]+\(",
                f'EXECUTE FUNCTION "{row["wrapper_name"]}"(',
                definition,
            )
        else:
            prefix, body = re.split(r"\bBEGIN\b", definition, maxsplit=1, flags=re.IGNORECASE)
            permit = (
                marker_update()
                if "BEFORE UPDATE" in prefix.upper()
                else allowed_delete(name, KEYS[name])
            )
            when = re.search(r"\bWHEN\b", prefix, flags=re.IGNORECASE)
            if when:
                prefix = (
                    prefix[: when.start()]
                    + "WHEN ("
                    + prefix[when.end() :]
                    + f") AND NOT ({permit}) "
                )
            else:
                prefix += f" WHEN NOT ({permit}) "
            replacement = prefix + "BEGIN" + body
        op.execute(replacement)


def forbidden(table, events, label):
    if pg():
        function = "aris_closed_forbidden_" + label
        op.execute(
            f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            "RAISE EXCEPTION 'closed ledger metadata is immutable' USING ERRCODE='23000'; END $$"
        )
        for event in events:
            suffix = event.lower().replace(" ", "_")
            op.execute(
                f"CREATE TRIGGER closed_{label}_{suffix} BEFORE {event} ON {table} "
                f"FOR EACH {'STATEMENT' if event == 'TRUNCATE' else 'ROW'} EXECUTE FUNCTION "
                f"{function}()"
            )
    else:
        for event in events:
            if event == "TRUNCATE":
                continue
            op.execute(
                f"CREATE TRIGGER closed_{label}_{event.lower()} BEFORE {event} ON {table} "
                "BEGIN SELECT RAISE(ABORT,'closed ledger metadata is immutable'); END"
            )


def upgrade():
    op.create_table(GUARD, sa.Column("id", sa.Integer(), primary_key=True))
    op.create_table(
        WORK,
        sa.Column(
            "work_id",
            sa.String(36),
            sa.ForeignKey("usage_week_retention_work.id"),
            primary_key=True,
        ),
        sa.Column(
            "transient_guard",
            sa.Integer(),
            sa.ForeignKey(GUARD + ".id", deferrable=True, initially="DEFERRED"),
        ),
        sa.Column("node_id", sa.String(128), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        *(
            sa.Column(n, sa.String(64), nullable=False)
            for n in ("proof_fingerprint", "source_proof_fingerprint")
        ),
        *(
            sa.Column(n, sa.Text(), nullable=False)
            for n in ("canonical_proof", "canonical_source_proof")
        ),
        *(
            sa.Column(n, sa.DateTime(timezone=True), nullable=False)
            for n in (
                "covered_since",
                "sealed_before",
                "protected_since",
                "created_at",
                "updated_at",
            )
        ),
        sa.Column("prior_work_id", sa.String(36), sa.ForeignKey(WORK + ".work_id")),
        sa.Column("prior_receipt_fingerprint", sa.String(64)),
        sa.Column("receipt_fingerprint", sa.String(64)),
        *(
            sa.Column(n, sa.BigInteger(), nullable=False)
            for n in (
                "through_revision",
                "recording_revision",
                "failures",
                "retired_entries",
                "retired_operations",
                "retired_segments",
            )
        ),
        sa.Column("available_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(128)),
        sa.CheckConstraint(
            "state IN ('ready','running','waiting','completed','failed') AND "
            "failures>=0 AND failures<=3 AND retired_entries>=0 AND retired_operations>=0 "
            "AND retired_segments>=0 AND through_revision>=0 AND length(proof_fingerprint)=64 "
            "AND length(canonical_proof)>0 AND length(canonical_proof)<=16384 AND "
            "updated_at>=created_at AND ((state='running' AND transient_guard=1) OR "
            "(state<>'running' AND transient_guard IS NULL))",
            name="ck_closed_ledger_work",
        ),
    )
    op.create_index("ix_usage_closed_ledger_work_node_id", WORK, ["node_id"])
    op.create_table(
        SOURCES,
        sa.Column("table_name", sa.String(128), primary_key=True),
        sa.Column("trigger_name", sa.String(128), primary_key=True),
        sa.Column("canonical_definition", sa.Text(), nullable=False),
        sa.Column("wrapper_name", sa.String(128)),
    )
    snapshot_guards()
    # PostgreSQL preserves all existing guards and FKs in place. SQLite's
    # batch recreation is used only for its isolated migrated test databases.
    if pg():
        op.alter_column(
            "usage_ledger_segments", "tail_entry_id", existing_type=sa.String(36), nullable=True
        )
    else:
        # Keep FK enforcement/triggers enabled. Legacy rename behavior avoids
        # rejecting other unchanged trigger text during the atomic copy/rename
        # gap where SQLite briefly cannot resolve the table's original name.
        op.execute("PRAGMA legacy_alter_table=ON")
        try:
            with op.batch_alter_table("usage_ledger_segments", recreate="always") as batch:
                batch.alter_column("tail_entry_id", existing_type=sa.String(36), nullable=True)
        finally:
            op.execute("PRAGMA legacy_alter_table=OFF")
    op.create_table(
        BOUNDARY,
        sa.Column("node_id", sa.String(128), primary_key=True),
        sa.Column("work_id", sa.String(36), sa.ForeignKey(WORK + ".work_id"), nullable=False),
        sa.Column(
            "segment_id",
            sa.String(36),
            sa.ForeignKey("usage_ledger_segments.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("sealed_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("canonical_boundary", sa.Text(), nullable=False),
        sa.Column("canonical_marker", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "revision>0 AND length(fingerprint)=64 AND length(canonical_boundary)>0 AND "
            "length(canonical_boundary)<=8192",
            name="ck_closed_ledger_boundary",
        ),
    )
    op.create_table(
        AUTH,
        sa.Column("work_id", sa.String(36), sa.ForeignKey(WORK + ".work_id"), primary_key=True),
        sa.Column("table_name", sa.String(128), primary_key=True),
        sa.Column("row_id", sa.String(128), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
    )
    install_guards()
    install_new_guards()
    forbidden(GUARD, ("INSERT", "UPDATE", "DELETE", "TRUNCATE"), "guard")
    forbidden(SOURCES, ("INSERT", "UPDATE", "DELETE", "TRUNCATE"), "sources")
    if pg():
        op.execute(
            "CREATE INDEX ix_closed_operation_entries ON usage_ledger_operations USING gin "
            "((canonical_result::jsonb -> 'entries'))"
        )
        op.execute(
            "CREATE INDEX ix_closed_operation_derivation ON usage_ledger_operations "
            "((canonical_request::jsonb ->> 'derivation_id'))"
        )
    op.create_index("ix_closed_stable_plan_run", "usage_stable_window_plans", ["node_id", "run_id"])


def install_new_guards():
    day_source = (
        "jsonb_array_elements(NEW.canonical_proof::jsonb -> 'days') d(value)"
        if pg()
        else "json_each(NEW.canonical_proof,'$.days') d"
    )
    day_count = (
        "jsonb_array_length(NEW.canonical_proof::jsonb -> 'days')"
        if pg()
        else "json_array_length(NEW.canonical_proof,'$.days')"
    )
    matches = (
        f"FROM {day_source} JOIN usage_daily_aggregate_retirements r ON "
        f"r.snapshot_id={text('d.value', 'snapshot_id')} AND r.work_id=NEW.work_id AND "
        f"r.source_summary_fingerprint={text('d.value', 'source_summary_fingerprint')} AND "
        f"r.aggregate_fingerprint={text('d.value', 'aggregate_fingerprint')}"
    )
    first = (
        "(SELECT min(" + text("r.canonical_aggregate", "query", "start_at") + ") " + matches + ")"
    )
    last = "(SELECT max(" + text("r.canonical_aggregate", "query", "end_at") + ") " + matches + ")"

    def instant(value):
        return f"({value})::timestamptz" if pg() else f"julianday({value})"

    work_scope = (
        "EXISTS (SELECT 1 FROM usage_week_retention_work p JOIN usage_daily_aggregate_work a "
        "ON a.work_id=p.id WHERE p.id=NEW.work_id AND a.state='completed' AND "
        + same(
            json_value("NEW.canonical_proof", "plan"),
            "a.canonical_scope::jsonb" if pg() else "json(a.canonical_scope)",
        )
        + " AND "
        + text("NEW.canonical_proof", "plan", "plan_id")
        + "=p.plan_id AND "
        + text("NEW.canonical_proof", "week")
        + "="
        + ("p.week::text" if pg() else "p.week")
        + " AND "
        + same(
            json_value("NEW.canonical_proof", "plan", "source"),
            json_value("p.canonical_request", "source"),
        )
        + " AND "
        + same(
            json_value("NEW.canonical_proof", "plan", "definition_fingerprint"),
            json_value("p.canonical_request", "definition_fingerprint"),
        )
        + " AND "
        + text("NEW.canonical_proof", "report_fingerprint")
        + "="
        + text("p.canonical_request", "report_fingerprint")
        + " "
        "AND p.state='completed' AND p.stage='done' AND p.fingerprint="
        + text("NEW.canonical_proof", "work_fingerprint")
        + " AND "
        + text("NEW.canonical_proof", "work_id")
        + "=NEW.work_id AND "
        + text("NEW.canonical_proof", "fingerprint")
        + "=NEW.proof_fingerprint AND "
        + text("NEW.canonical_proof", "plan", "source", "node_id")
        + "=NEW.node_id) AND "
        + f"{day_count} BETWEEN 7 AND 32 AND (SELECT count(*) {matches})={day_count} AND "
        + f"(SELECT count(DISTINCT {text('d.value', 'day')}) FROM {day_source})=7 AND "
        + f"NOT EXISTS (SELECT 1 {matches} WHERE {text('d.value', 'day')}<>"
        + (
            text("r.canonical_aggregate", "buckets", "0", "local_period_start")
            if pg()
            else "json_extract(r.canonical_aggregate,'$.buckets[0].local_period_start')"
        )
        + ") AND "
        + f"(SELECT min({text('d.value', 'day')}) FROM {day_source})="
        + text("NEW.canonical_proof", "week")
        + " AND "
        + f"(SELECT max({text('d.value', 'day')}) FROM {day_source})="
        + (
            f"(({text('NEW.canonical_proof', 'week')})::date+6)::text"
            if pg()
            else f"date({text('NEW.canonical_proof', 'week')},'+6 days')"
        )
        + " AND "
        + (
            f"NOT EXISTS (SELECT 1 {matches} JOIN usage_day_snapshot_provenance h ON "
            f"h.snapshot_id=r.snapshot_id "
        )
        + "WHERE h.node_id<>NEW.node_id OR "
        + text("r.canonical_aggregate", "query", "node_id")
        + "<>NEW.node_id OR "
        + text("r.canonical_aggregate", "query", "timezone")
        + "<>"
        + text("NEW.canonical_proof", "plan", "timezone")
        + " OR "
        + text("r.canonical_receipt", "snapshot_fingerprint")
        + "<>"
        + text("d.value", "snapshot_fingerprint")
        + ") AND "
        + same(instant("NEW.sealed_before"), instant(last))
        + " AND ("
        + "(NEW.prior_work_id IS NULL AND NEW.prior_receipt_fingerprint IS NULL AND "
        + same(instant("NEW.covered_since"), instant(first))
        + ") OR "
        + f"EXISTS (SELECT 1 FROM {WORK} previous WHERE previous.work_id=NEW.prior_work_id "
        + "AND previous.state='completed' AND previous.node_id=NEW.node_id AND "
        + "previous.receipt_fingerprint=NEW.prior_receipt_fingerprint AND "
        + same(instant("previous.sealed_before"), instant(first))
        + " AND "
        + same("NEW.covered_since", "previous.covered_since")
        + ")) AND "
        + f"{instant('NEW.covered_since')} < {instant('NEW.sealed_before')} AND "
        + f"{instant('NEW.sealed_before')} <= {instant('NEW.protected_since')}"
    )
    zone = text("NEW.canonical_proof", "plan", "timezone")
    keep = integer("NEW.canonical_proof", "plan", "keep_complete_weeks")
    cutoff = (
        f"((date_trunc('week',CURRENT_TIMESTAMP AT TIME ZONE {zone})-({keep}*INTERVAL '1 "
        f"week')) AT TIME ZONE {zone})"
        if pg()
        else f"julianday(aris_week_start(CURRENT_TIMESTAMP,{zone},{keep}))"
    )
    work_scope += f" AND {instant('NEW.protected_since')}<={cutoff}"
    source_scope = (
        "CASE WHEN NEW.canonical_source_proof='' THEN NEW.source_proof_fingerprint='"
        + "0" * 64
        + "' AND NEW.state IN ('ready','waiting','failed') ELSE "
        + text("NEW.canonical_source_proof", "fingerprint")
        + "=NEW.source_proof_fingerprint AND "
        + text("NEW.canonical_source_proof", "node_id")
        + "=NEW.node_id AND "
        + text("NEW.canonical_source_proof", "work_id")
        + "=NEW.work_id AND "
        + text("NEW.canonical_source_proof", "daily_proof_fingerprint")
        + "=NEW.proof_fingerprint END"
    )
    source = "NEW.canonical_source_proof"
    checks = array_rows(json_value(source, "checks"), "c")
    proof_days = array_rows(json_value("NEW.canonical_proof", "days"), "pd")
    check = "c.value"
    check_start, check_end = instant(text(check, "start_at")), instant(text(check, "end_at"))
    checked_revision = integer(source, "checked_through", "revision")
    checked_fp = text(source, "checked_through", "fingerprint")
    anchor_revision = integer(check, "anchor", "revision")
    anchor_fp = text(check, "anchor", "fingerprint")
    true = "'true'" if pg() else "1"
    headers = (
        "EXISTS (SELECT 1 FROM usage_day_snapshot_provenance h JOIN usage_window_snapshots s "
        "ON s.id=h.snapshot_id WHERE h.node_id=NEW.node_id AND "
        + same(instant("s.start_at"), check_start)
        + " AND "
        + same(instant("s.end_at"), check_end)
        + " AND "
        + same(json_value(check, "anchor"), json_value("h.canonical_provenance", "ledger"))
        + (
            " AND EXISTS (SELECT 1 FROM usage_day_detail_retirements detail JOIN "
            "usage_coverage_build_plans plan "
        )
        + "ON plan.id="
        + text("detail.canonical_request", "build_plan_id")
        + " WHERE detail.snapshot_id=h.snapshot_id AND detail.node_id=NEW.node_id AND "
        + text(check, "configuration_fingerprint")
        + "="
        + text("plan.canonical_plan", "request", "expected_configuration_fingerprint")
        + ")"
        + f" AND EXISTS (SELECT 1 FROM {proof_days} WHERE "
        + text("pd.value", "snapshot_id")
        + "=h.snapshot_id AND "
        + text("pd.value", "snapshot_fingerprint")
        + "=h.snapshot_fingerprint AND "
        + text("pd.value", "source_summary_fingerprint")
        + "=h.rollup_fingerprint))"
    )
    anchor_present = (
        f"({anchor_revision}=0 AND {anchor_fp} IS NULL) OR EXISTS (SELECT 1 FROM "
        f"usage_ledger_entries e "
        f"WHERE e.node_id=NEW.node_id AND e.revision={anchor_revision} AND "
        f"e.fingerprint={anchor_fp}) OR "
        f"EXISTS (SELECT 1 FROM {BOUNDARY} b WHERE b.node_id=NEW.node_id AND "
        f"b.revision={anchor_revision} AND "
        + text("b.canonical_boundary", "segment", "head", "fingerprint")
        + f"={anchor_fp})"
    )
    unchanged = (
        f"NOT EXISTS (SELECT 1 FROM usage_ledger_entries e WHERE e.node_id=NEW.node_id AND "
        f"e.revision>{anchor_revision} "
        f"AND e.revision<={checked_revision} AND e.start_at<{instant(text(check, 'end_at'))} "
        f"AND e.end_at>{instant(text(check, 'start_at'))})"
    )
    # Compare SQLite timestamps in Julian days rather than lexicographic ISO strings.
    if not pg():
        unchanged = unchanged.replace("e.start_at<", "julianday(e.start_at)<").replace(
            "e.end_at>", "julianday(e.end_at)>"
        )
    valid_check = " AND ".join(
        (
            text(check, "node_id") + "=NEW.node_id",
            text(check, "sources_unchanged") + "=" + true,
            text(check, "anchor_unchanged") + "=" + true,
            same(json_value(check, "checked_through"), json_value(source, "checked_through")),
            headers,
            "(" + anchor_present + ")",
            unchanged,
        )
    )
    # Only the first frozen proof is checked against the current ledger; after
    # its fence has committed, immutable exact source JSON cannot be changed.
    fresh_source = (
        f"{array_count(json_value(source, 'checks'))}=7 AND "
        f"(SELECT count(DISTINCT {text(check, 'start_at')}) FROM {checks})=7 AND "
        f"NOT EXISTS (SELECT 1 FROM {checks} WHERE NOT COALESCE(({valid_check}),"
        + ("false" if pg() else "0")
        + ")) AND "
        + text(source, "checked_through", "node_id")
        + "=NEW.node_id AND ("
        + (
            f"EXISTS (SELECT 1 FROM usage_ledger_state l WHERE l.node_id=NEW.node_id AND "
            f"l.revision={checked_revision} AND l.fingerprint={checked_fp})"
        )
        + (
            f" OR ({checked_revision}=0 AND {checked_fp} IS NULL AND NOT EXISTS (SELECT 1 "
            f"FROM usage_ledger_state l WHERE l.node_id=NEW.node_id)))"
        )
    )
    source_scope += (
        " AND CASE WHEN NEW.canonical_source_proof='' OR OLD.canonical_source_proof<>'' THEN "
        + ("true" if pg() else "1")
        + " ELSE ("
        + fresh_source
        + ") END"
    )
    work_insert = (
        "NEW.state='ready' AND NEW.transient_guard IS NULL AND NEW.through_revision=0 "
        "AND NEW.recording_revision=0 AND NEW.retired_entries=0 AND NEW.retired_operations=0 "
        "AND NEW.retired_segments=0 AND NEW.failures=0 AND NEW.receipt_fingerprint IS NULL "
        "AND NEW.canonical_source_proof='' AND NEW.source_proof_fingerprint='"
        + "0" * 64
        + "' AND ("
        + work_scope
        + ")"
    )
    fixed = " AND ".join(
        same("NEW." + c, "OLD." + c)
        for c in (
            "work_id",
            "node_id",
            "proof_fingerprint",
            "canonical_proof",
            "sealed_before",
            "created_at",
        )
    )
    unchanged_source = " AND ".join(
        same("NEW." + c, "OLD." + c)
        for c in (
            "canonical_source_proof",
            "source_proof_fingerprint",
            "covered_since",
            "prior_work_id",
            "prior_receipt_fingerprint",
        )
    )
    work_update = (
        f"({fixed}) AND OLD.state<>'completed' AND ({work_scope}) AND ({source_scope}) AND "
        f"(OLD.canonical_source_proof='' OR ({unchanged_source})) AND "
        "NEW.through_revision>=OLD.through_revision AND "
        "NEW.recording_revision>=OLD.recording_revision "
        "AND NEW.retired_entries>=OLD.retired_entries AND "
        "NEW.retired_operations>=OLD.retired_operations "
        "AND NEW.retired_segments>=OLD.retired_segments AND (NEW.state='running' OR "
        f"NOT EXISTS (SELECT 1 FROM {AUTH} a WHERE a.work_id=NEW.work_id)) AND "
        "((NEW.state='completed' AND length(NEW.receipt_fingerprint)=64) OR "
        "(NEW.state<>'completed' AND NEW.receipt_fingerprint IS NULL))"
    )
    checked_trigger(WORK, "work_insert", "INSERT", work_insert)
    checked_trigger(WORK, "work_update", "UPDATE", work_update)
    forbidden(WORK, ("DELETE", "TRUNCATE"), "work")
    auth_insert = auth_scope()
    checked_trigger(AUTH, "auth_insert", "INSERT", auth_insert)
    checked_trigger(
        AUTH,
        "auth_delete",
        "DELETE",
        f"EXISTS (SELECT 1 FROM {WORK} w WHERE w.work_id=OLD.work_id AND w.state='running' AND "
        f"w.transient_guard=1)",
    )
    forbidden(AUTH, ("UPDATE", "TRUNCATE"), "auth")
    header = (
        f"EXISTS (SELECT 1 FROM {WORK} w JOIN usage_ledger_segments s ON s.id=NEW.segment_id "
        "WHERE w.work_id=NEW.work_id AND w.node_id=NEW.node_id AND w.state='running' "
        "AND w.transient_guard=1 AND w.through_revision=NEW.revision AND "
        + same("NEW.sealed_before", "w.sealed_before")
        + " AND "
        + text("NEW.canonical_boundary", "fingerprint")
        + "=NEW.fingerprint AND "
        + text("NEW.canonical_boundary", "source_proof_fingerprint")
        + "=w.source_proof_fingerprint AND "
        + text("NEW.canonical_boundary", "daily_proof_fingerprint")
        + "=w.proof_fingerprint AND "
        + text("NEW.canonical_boundary", "segment", "id")
        + "=s.id AND "
        + text("NEW.canonical_boundary", "segment", "fingerprint")
        + "=s.fingerprint AND "
        + text("NEW.canonical_boundary", "segment", "configuration_fingerprint")
        + "=s.configuration_fingerprint AND "
        + f"{text('NEW.canonical_boundary', 'segment', 'head', 'revision')}="
        + ("s.last_revision::text" if pg() else "s.last_revision")
        + " AND "
        + text("NEW.canonical_marker", "assessment_scope")
        + "='closed_ledger_segment' AND "
        + text("NEW.canonical_marker", "boundary_fingerprint")
        + "=NEW.fingerprint AND "
        + text("NEW.canonical_marker", "segment_id")
        + "=s.id AND "
        + "(s.tail_entry_id IS NULL OR EXISTS (SELECT 1 FROM usage_ledger_entries e WHERE "
        + "e.id=s.tail_entry_id AND e.node_id=NEW.node_id AND e.revision=NEW.revision AND "
        + "e.fingerprint="
        + text("NEW.canonical_boundary", "segment", "head", "fingerprint")
        + ")) AND "
        + same(instant(text("NEW.canonical_boundary", "minimum_start")), instant("s.minimum_start"))
        + " AND "
        + same(instant(text("NEW.canonical_boundary", "maximum_end")), instant("s.maximum_end"))
        + " AND "
        + text("NEW.canonical_boundary", "first_revision")
        + "="
        + ("s.first_revision::text" if pg() else "s.first_revision")
        + " AND s.minimum_start>=w.covered_since AND s.maximum_end<=w.sealed_before AND "
        + "(s.tail_entry_id IS NULL OR NOT EXISTS (SELECT 1 FROM "
        + array_rows(json_value("s.canonical_segment", "entries"), "member")
        + f" WHERE NOT EXISTS (SELECT 1 FROM {AUTH} authority WHERE authority.work_id=w.work_id "
        + "AND authority.table_name='usage_ledger_entries' AND authority.row_id="
        + text("member.value", "entry_id")
        + "))))"
    )
    checked_trigger(BOUNDARY, "boundary_insert", "INSERT", header)
    checked_trigger(
        BOUNDARY,
        "boundary_update",
        "UPDATE",
        f"({header}) AND NEW.node_id=OLD.node_id AND NEW.revision>=OLD.revision AND "
        f"{instant('NEW.sealed_before')}>={instant('OLD.sealed_before')} AND "
        + text("NEW.canonical_boundary", "previous_boundary_fingerprint")
        + "=OLD.fingerprint",
    )
    forbidden(BOUNDARY, ("DELETE", "TRUNCATE"), "boundary")


def checked_trigger(table, label, event, condition):
    if pg():
        op.execute(
            f"CREATE FUNCTION aris_closed_{label}() RETURNS trigger LANGUAGE plpgsql AS $$ "
            f"BEGIN IF NOT COALESCE(({condition}),false) THEN RAISE EXCEPTION 'closed ledger "
            f"scope differs' "
            "USING ERRCODE='23000'; END IF; RETURN "
            + ("OLD" if event == "DELETE" else "NEW")
            + "; END $$"
        )
        op.execute(
            f"CREATE TRIGGER closed_{label} BEFORE {event} ON {table} FOR EACH ROW "
            f"EXECUTE FUNCTION aris_closed_{label}()"
        )
    else:
        op.execute(
            f"CREATE TRIGGER closed_{label} BEFORE {event} ON {table} WHEN "
            f"COALESCE(({condition}),0)=0 "
            "BEGIN SELECT RAISE(ABORT,'closed ledger scope differs'); END"
        )


def auth_scope():
    def authorized(name, key):
        return (
            f"EXISTS (SELECT 1 FROM {AUTH} a WHERE a.work_id=NEW.work_id AND "
            f"a.table_name='{name}' AND a.row_id={key})"
        )

    entry = (
        "EXISTS (SELECT 1 FROM usage_ledger_entries e WHERE e.id=NEW.row_id AND "
        "e.node_id=w.node_id "
        "AND e.revision<=w.through_revision AND e.fingerprint=NEW.fingerprint "
        "AND e.start_at>=w.covered_since AND e.end_at<=w.sealed_before AND "
        "e.recorded_at<w.protected_since)"
    )
    # The first wave consists of exact entry/operation identifiers. All remaining
    # authorization rows must join those already authorized immutable sources.
    operation_members = (
        "jsonb_array_elements_text(o.canonical_result::jsonb -> 'entries') m(value)"
        if pg()
        else "json_each(o.canonical_result,'$.entries') m"
    )
    ops = (
        "EXISTS (SELECT 1 FROM usage_ledger_operations o WHERE o.id=NEW.row_id "
        "AND o.created_at<w.protected_since AND o.result_fingerprint=NEW.fingerprint AND ("
        + (
            f"(EXISTS (SELECT 1 FROM {operation_members}) AND NOT EXISTS (SELECT 1 FROM "
            f"{operation_members} WHERE NOT "
        )
        + authorized("usage_ledger_entries", "m.value")
        + ")) OR "
        + "EXISTS (SELECT 1 FROM usage_stable_recording_links l WHERE l.operation_id=o.id AND "
        + authorized("usage_ledger_entries", "l.entry_id")
        + (
            ") AND NOT EXISTS (SELECT 1 FROM usage_stable_recording_links retained WHERE "
            "retained.operation_id=o.id AND NOT "
        )
        + authorized("usage_ledger_entries", "retained.entry_id")
        + ")) )"
    )
    conditions = {
        "usage_ledger_entries": entry,
        "usage_ledger_operations": ops,
        "usage_ledger_claims": authorized("usage_ledger_entries", "NEW.row_id"),
        "usage_ledger_entry_retirements": authorized("usage_ledger_entries", "NEW.row_id"),
        "usage_ledger_operation_retirements": authorized("usage_ledger_operations", "NEW.row_id"),
    }
    joins = {
        "usage_derivation_retirements": (
            "derivation_id",
            "operation_id",
            "usage_ledger_operations",
        ),
        "usage_stable_recording_links": ("operation_id", "operation_id", "usage_ledger_operations"),
        "usage_run_recordings": ("id", "ledger_operation_id", "usage_ledger_operations"),
        "usage_recording_jobs": ("id", "recording_id", "usage_ledger_operations"),
        "usage_acceptance_retirements": ("key", "derivation_id", "usage_derivation_retirements"),
        "usage_stable_dispatch_states": ("key", "key", "usage_stable_window_plans"),
    }
    for name, (key, ref, parent) in joins.items():
        conditions[name] = (
            f'EXISTS (SELECT 1 FROM {name} r WHERE r."{key}"=NEW.row_id AND '
            + authorized(parent, "r." + ref)
            + ")"
        )
    conditions["usage_stable_recording_links"] += (
        " AND EXISTS (SELECT 1 FROM usage_stable_recording_links l WHERE "
        "l.operation_id=NEW.row_id AND " + authorized("usage_ledger_entries", "l.entry_id") + ")"
    )
    conditions["usage_stable_window_acceptances"] = (
        "EXISTS (SELECT 1 FROM usage_stable_recording_links l WHERE l.window_key=NEW.row_id AND "
        + authorized("usage_stable_recording_links", "l.operation_id")
        + ")"
    )
    conditions["usage_derivations"] = (
        "EXISTS (SELECT 1 FROM usage_ledger_operations o WHERE "
        + text("o.canonical_request", "derivation_id")
        + "=NEW.row_id AND "
        + authorized("usage_ledger_operations", "o.id")
        + ") OR "
        + (
            "EXISTS (SELECT 1 FROM usage_derivation_retirements r WHERE "
            "r.derivation_id=NEW.row_id AND "
        )
        + authorized("usage_derivation_retirements", "r.derivation_id")
        + ")"
    )
    conditions["usage_derivations"] = (
        "("
        + conditions["usage_derivations"]
        + ") AND "
        + "NOT EXISTS (SELECT 1 FROM usage_ledger_operations retained WHERE "
        + text("retained.canonical_request", "derivation_id")
        + "=NEW.row_id AND NOT "
        + authorized("usage_ledger_operations", "retained.id")
        + ") AND "
        + "NOT EXISTS (SELECT 1 FROM usage_ledger_operation_retirements retained WHERE "
        + "retained.derivation_id=NEW.row_id AND NOT "
        + authorized("usage_ledger_operation_retirements", "retained.operation_id")
        + ")"
    )
    conditions["usage_recording_receipt_order"] = (
        "EXISTS (SELECT 1 FROM usage_recording_receipt_order r WHERE r.receipt_id=NEW.row_id AND "
        "r.node_id=w.node_id AND ("
        + authorized("usage_ledger_operations", "r.receipt_id")
        + " OR "
        + authorized("usage_run_recordings", "r.receipt_id")
        + "))"
    )
    conditions["usage_ledger_segments"] = (
        "EXISTS (SELECT 1 FROM usage_ledger_segments s WHERE s.id=NEW.row_id AND "
        "s.node_id=w.node_id AND s.last_revision<w.through_revision AND "
        "s.fingerprint=NEW.fingerprint)"
    )
    conditions["usage_stable_window_plans"] = (
        "EXISTS (SELECT 1 FROM usage_stable_window_plans p WHERE p.key=NEW.row_id AND "
        "p.node_id=w.node_id AND p.closed AND p.next_window=p.planned_windows AND "
        "p.updated_at<w.protected_since AND NOT EXISTS (SELECT 1 FROM "
        "usage_stable_window_acceptances s "
        "WHERE s.node_id=p.node_id AND s.run_id=p.run_id AND NOT "
        + authorized("usage_stable_window_acceptances", "s.key")
        + "))"
    )
    cases = " OR ".join(
        f"(NEW.table_name='{name}' AND ({condition}))" for name, condition in conditions.items()
    )
    return (
        f"EXISTS (SELECT 1 FROM {WORK} w WHERE w.work_id=NEW.work_id AND "
        f"w.state='running' AND w.transient_guard=1 AND ({cases}))"
    )


def downgrade():
    for name in (AUTH, BOUNDARY, WORK):
        if op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {name}")):
            raise RuntimeError("closed ledger history requires forward repair")
    rows = op.get_bind().execute(sa.text(f"SELECT * FROM {SOURCES}")).mappings().all()
    for row in rows:
        op.execute(
            f'DROP TRIGGER IF EXISTS "{row["trigger_name"]}"'
            + (f' ON "{row["table_name"]}"' if pg() else "")
        )
        op.execute(row["canonical_definition"])
        if row["wrapper_name"]:
            op.execute(f'DROP FUNCTION "{row["wrapper_name"]}"()')
    op.drop_index("ix_closed_stable_plan_run", table_name="usage_stable_window_plans")
    if pg():
        op.drop_index("ix_closed_operation_entries", table_name="usage_ledger_operations")
        op.drop_index("ix_closed_operation_derivation", table_name="usage_ledger_operations")
    for name in (AUTH, BOUNDARY, WORK, SOURCES, GUARD):
        op.drop_table(name)
    if pg():
        for label in (
            "work_insert",
            "work_update",
            "auth_insert",
            "auth_delete",
            "boundary_insert",
            "boundary_update",
        ):
            op.execute(f"DROP FUNCTION aris_closed_{label}()")
        for label in ("work", "auth", "boundary", "guard", "sources"):
            op.execute(f"DROP FUNCTION aris_closed_forbidden_{label}()")
        op.alter_column(
            "usage_ledger_segments", "tail_entry_id", existing_type=sa.String(36), nullable=False
        )
    else:
        op.execute("PRAGMA legacy_alter_table=ON")
        try:
            with op.batch_alter_table("usage_ledger_segments", recreate="always") as batch:
                batch.alter_column("tail_entry_id", existing_type=sa.String(36), nullable=False)
        finally:
            op.execute("PRAGMA legacy_alter_table=OFF")
        for row in rows:
            if row["table_name"] == "usage_ledger_segments":
                op.execute(row["canonical_definition"])
