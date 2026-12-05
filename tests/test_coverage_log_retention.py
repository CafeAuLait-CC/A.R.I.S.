from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from aris.apps.composition.coverage_log_retention import (
    ADMITTED,
    CAPTURED,
    SOURCE,
    CoverageLogRetention,
)
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.coverage_build_schemas import AdvanceCoverageBuild
from aris.modules.lyra.coverage_repo import ProcessingCoverageRepository
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from tests.test_completed_build_retirement import (
    CONTEXT,
    acceptance,
    admin_state,
    batch,
    derivations,
    drain,
    history_state,
    ledger,
    partition_recording,
    seal_request,
    setup,
    stable_recording,
)
from tests.test_usage_ledger import POST

__all__ = [
    "acceptance",
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "stable_recording",
]


def owner(build, plan, maintenance, *, enabled=True):
    trace = TraceRetentionPlan(
        plan_id=uuid4(),
        definition_fingerprint="a" * 64,
        source=plan.source.query,
        timezone=plan.request.query.timezone,
        keep_complete_weeks=1,
        trace=plan.configuration.trace,
    )
    return CoverageLogRetention(
        build.sessions,
        (trace,),
        enabled=enabled,
        clock=lambda: maintenance.clock() + timedelta(days=14),
    )


def family_counts(build):
    with build.sessions() as db:
        return {
            t: int(
                db.scalar(
                    text("SELECT count(*) FROM domain_events WHERE event_type=:type"), {"type": t}
                )
            )
            for t in (SOURCE, CAPTURED, ADMITTED)
        }


def test_original_completed_build_two_phase_core_exit_replay_and_restart(
    stable_recording, record_property, client
):
    from zoneinfo import ZoneInfo

    from aris.apps.composition.coverage_log_retention import following_week

    ny = ZoneInfo("America/New_York")
    assert following_week(datetime(2026, 10, 26, 0, 30, tzinfo=ny), "America/New_York") == datetime(
        2026, 11, 2, 0, 0, tzinfo=ny
    )
    build, plan, maintenance, cutoff = setup(stable_recording)
    from aris.modules.lyra.trace_attestation_schemas import TraceAttestationRequest
    from aris.modules.lyra.trace_consumer_schemas import (
        UsageTraceConsumeContext,
        UsageTraceConsumeRequest,
    )
    from tests.test_coverage_builds import build_request
    from tests.test_heartbeat import beat, heartbeat

    trace = build.coverage.attestations.verifier
    clock = stable_recording[2][2][4]
    context = UsageTraceConsumeContext(request_id="coverage-log-full-batch-source")
    for _ in range(32 - trace.position().revision):
        before = trace.position()
        seq = before.after_seq + 1
        assert beat(client, heartbeat(seq=seq)).status_code == 200
        clock["now"] = max(datetime.now(UTC), clock["now"]) + timedelta(seconds=1)
        receipt = trace.consume(
            context,
            UsageTraceConsumeRequest(
                id=uuid4(),
                expected_configuration_fingerprint=trace.configuration.fingerprint,
                expected_revision=before.revision,
                through_seq=seq,
                limit=1,
            ),
        )
        original = trace.exact(receipt.id)
        build.coverage.attestations.record(
            context,
            TraceAttestationRequest(
                id=uuid4(),
                record_id=original.request.id,
                expected_record_fingerprint=original.fingerprint,
                source_cutoff=trace._now(),
            ),
        )
    plan = build.create(POST, build_request(build))
    saved = drain(build, plan).snapshot
    with build.sessions() as db:
        original_manifest = ProcessingCoverageRepository(db).get(
            next(iter(saved.window.manifests)).id
        )
    assert original_manifest is not None
    assert owner(build, plan, maintenance).discover() == 0  # No seal is never permission.
    seal = maintenance.seal(CONTEXT, seal_request(plan, saved, cutoff))
    active = owner(build, plan, maintenance)
    assert active.discover() == 0  # The genuine domain proofs still exist.
    maintenance.retire(CONTEXT, batch(seal))
    disabled = owner(build, plan, maintenance, enabled=False)
    assert disabled.discover() == 0 and disabled.run_once() == {"state": "idle"}
    current = owner(build, plan, maintenance)
    current.clock = maintenance.clock
    assert current.discover() == 0
    before = family_counts(build)
    # Anti-revival applies even with the new maintenance flag disabled.
    with pytest.raises(DomainError) as expired:
        build.coverage.record(POST, original_manifest.analysis.request)
    assert expired.value.status == 410
    assert family_counts(build) == before
    # The same finished scan wakes on the actual old domain-proof retirement epoch.
    assert active.discover() == 1
    assert len(seal.proofs) == 32
    from aris.modules.lyra.coverage_log_reader import CoverageLogStep

    with build.sessions() as db:
        fact = next(iter(active.pending.values()))[0]
        revision = seal.first_revision
        source = active.reader.sources_in_transaction(db, fact, (revision,))[revision]
        row = db.execute(
            text(
                "SELECT event_id,recorded_at FROM domain_events WHERE event_type=:type "
                "AND aggregate_id=:id AND aggregate_version=:version"
            ),
            {"type": SOURCE, "id": str(plan.request.id), "version": revision + 1},
        ).one()
        from aris.core.time import utc

        step = CoverageLogStep(
            revision=revision,
            event_id=row.event_id,
            created_at=utc(
                datetime.fromisoformat(row.recorded_at)
                if isinstance(row.recorded_at, str)
                else row.recorded_at
            ),
        )
        assert active.reader.matches(fact, source, step)
        assert not active.reader.matches(
            fact, source, step.model_copy(update={"event_id": uuid4()})
        )
        assert not active.reader.matches(
            fact, source.model_copy(update={"fingerprint": "0" * 64}), step
        )
    import time

    calls = []
    native = build.sessions.kw["bind"].dialect.name == "postgresql"

    def budget_query(*args):
        calls.append(1)
        if native:
            time.sleep(0.1)

    event.listen(build.sessions.kw["bind"], "before_cursor_execute", budget_query)
    began = time.monotonic()
    try:
        while active.pending:
            value = active.run_once()
            assert value["state"] in {"ready", "completed"}, value
    finally:
        event.remove(build.sessions.kw["bind"], "before_cursor_execute", budget_query)
    record_property(
        "actual_writer_profile",
        {
            "proofs": len(seal.proofs),
            "statements": len(calls),
            "seconds": time.monotonic() - began,
            "latency_ms": 100 if native else 0,
        },
    )
    assert family_counts(build) == {SOURCE: 0, CAPTURED: 0, ADMITTED: before[ADMITTED]}
    with build.sessions() as db:
        assert BuildSealRepository(db).get(plan.request.id) == seal
    assert build.finish(POST, plan.request.id).duplicate
    assert build.windows.exact(plan.window_id) == saved
    with pytest.raises(DomainError) as again:
        build.advance(
            POST,
            AdvanceCoverageBuild(
                id=plan.request.id,
                expected_plan_fingerprint=plan.fingerprint,
                expected_revision=plan.start_revision,
            ),
        )
    assert again.value.status == 410 and family_counts(build)[SOURCE] == 0
    restarted = owner(build, plan, maintenance)
    assert restarted.discover() == 0
    assert restarted.run_once() == {"state": "idle"}
    queries = []
    engine = build.sessions.kw["bind"]

    def observed(conn, cursor, statement, *args):
        if "canonical_" in statement or "domain_events" in statement or "audit_logs" in statement:
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", observed)
    try:
        assert restarted.discover() == 0 and restarted.run_once() == {"state": "idle"}
    finally:
        event.remove(engine, "before_cursor_execute", observed)
    assert not queries


def test_real_captured_event_fk_rolls_back_both_coverage_phases(stable_recording):
    build, plan, maintenance, cutoff = setup(stable_recording)
    saved = drain(build, plan).snapshot
    seal = maintenance.seal(CONTEXT, seal_request(plan, saved, cutoff))
    maintenance.retire(CONTEXT, batch(seal))
    active = owner(build, plan, maintenance)
    assert active.discover() == 1
    before = family_counts(build)
    with build.sessions.begin() as db:
        target = db.scalar(
            text("SELECT event_id FROM domain_events WHERE event_type=:type LIMIT 1"),
            {"type": CAPTURED},
        )
        db.execute(
            text(
                "CREATE TABLE fixture_coverage_core_ref(id varchar(36) PRIMARY KEY "
                "REFERENCES domain_events(event_id))"
            )
        )
        db.execute(text("INSERT INTO fixture_coverage_core_ref(id) VALUES(:id)"), {"id": target})
    try:
        value = active.run_once()
        assert value["state"] == "waiting" and value["reason"] == "INTERNAL_ERROR", value
        assert family_counts(build) == before
        with build.sessions() as db:
            assert BuildSealRepository(db).get(plan.request.id) == seal
    finally:
        with build.sessions.begin() as db:
            db.execute(text("DROP TABLE fixture_coverage_core_ref"))
    # A genuine consumer pin is visible and never marks both phases complete.
    from aris.core.relay.schemas import EventSelector

    key = next(iter(active.pending))
    fact, before_scope, _ = active.pending[key]
    active.captured.subscribers = lambda: (EventSelector(event_type=CAPTURED, event_version=1),)
    active.available[key] = active.clock()
    pinned = active.run_once()
    assert pinned["state"] == "blocked" and pinned["remaining"] == len(seal.proofs)
    assert active.blocked_count() == 1 and active.remaining_count() == len(seal.proofs)
    assert active.next_due_at() > active.clock()
    with build.sessions() as db:
        from aris.apps.composition.coverage_log_retention import CAPTURED_POLICY, SOURCE_POLICY

        assert not active.source.completed(db, active._scope(fact, before_scope, SOURCE_POLICY))
        assert not active.captured.completed(db, active._scope(fact, before_scope, CAPTURED_POLICY))
    assert family_counts(build) == before
    # Restart reevaluates a now-removed pin without resetting the old failure audit.
    restarted = owner(build, plan, maintenance)
    assert restarted.discover() == 1
    while restarted.pending:
        assert restarted.run_once()["state"] in {"ready", "completed"}
    assert family_counts(build)[SOURCE] == family_counts(build)[CAPTURED] == 0
