from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from time import monotonic
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
from aris.modules.lyra.coverage_fragment_repo import CoverageFragmentRepository
from aris.modules.lyra.coverage_stream_models import CoverageStreamRow, CoverageStreamStepRow
from aris.modules.lyra.coverage_stream_prefix import StreamSourcePrefixService
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_schemas import AdvanceCoverageStream, CreateCoverageStream
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.coverage_stream_sources import stream_source_floor
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.source_prefix_schemas import AdvanceSourcePrefix
from aris.modules.lyra.source_prefix_service import SourcePrefixService
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeRequest
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.vega.models import AgentMessage
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from tests.test_administration import NOW
from tests.test_coverage_fragments import (
    adjustments,
    admin_state,
    closed,
    consumer,
    coverage,
    derivations,
    fragments,
    history_state,
    ledger,
    partition_recording,
)
from tests.test_processing_coverage import attest
from tests.test_resource_telemetry import put, resource_batch
from tests.test_trace_consumer import CONTEXT
from tests.test_usage_ledger import POST

__all__ = [
    "admin_state",
    "adjustments",
    "closed",
    "consumer",
    "coverage",
    "derivations",
    "fragments",
    "history_state",
    "ledger",
    "partition_recording",
]


def incoming(state):
    return AdvanceCoverageStream(
        id=uuid4(),
        stream_id=state.plan.request.id,
        expected_stream_fingerprint=state.plan.fingerprint,
        expected_revision=state.position.revision,
        expected_position_fingerprint=state.position.fingerprint,
    )


def create(service, *, start=10, end=70, prefix=None):
    config = service.coverage.configuration
    request = CreateCoverageStream(
        id=uuid4(),
        query=UsageWindowQuery(
            node_id=config.trace.node_id,
            start_at=NOW + timedelta(seconds=start),
            end_at=NOW + timedelta(seconds=end),
        ),
        expected_configuration_fingerprint=config.fingerprint,
        prefix_checkpoint=prefix,
    )
    return service.create(CONTEXT, request)


def counts(service):
    with service.sessions() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(model))
            for model in (
                CoverageStreamRow,
                CoverageStreamStepRow,
                CoverageFragmentRow,
                DomainEvent,
                OutboxEntry,
                AuditEntry,
            )
        )


def next_source(state, seconds):
    payload = resource_batch(seq=10, observed_at=NOW + timedelta(seconds=seconds))
    payload["resources"]["compute"].update(reported_processes=0, gpus=[])
    assert put(state.ledger[4], payload).status_code == 200
    trace = state.service.attestations.verifier
    result = trace.consume(
        CONTEXT,
        UsageTraceConsumeRequest(
            id=uuid4(),
            expected_configuration_fingerprint=trace.configuration.fingerprint,
            expected_revision=2,
            through_seq=10,
        ),
    )
    return attest(state.service.attestations, trace, trace.exact(result.id))


def test_step_loads_and_verifies_its_fragment_in_one_statement(fragments, monkeypatch):
    capture, state = fragments
    state.writer.record(POST, state.incoming)
    service = CoverageStreamService(capture)
    step = service.advance(CONTEXT, incoming(create(service))).step
    assert step.fragment is not None
    statements = []

    def track(conn, cursor, statement, *args):
        statements.append(statement)

    with service.sessions() as db:
        repo = CoverageStreamRepository(db)
        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", track)
        try:
            assert repo.step(step.request.id) == step
        finally:
            event.remove(engine, "before_cursor_execute", track)
        assert len(statements) == 1
        assert repo.step(uuid4()) is None
        monkeypatch.setattr(CoverageFragmentRepository, "decode_capture", lambda row: None)
        with pytest.raises(DomainError) as error:
            repo.step(step.request.id)
        assert error.value.code == "DEPENDENCY_UNAVAILABLE"


def test_stream_resumes_after_idle_and_restart_without_repeating_old_source_steps(fragments):
    capture, state = fragments
    state.writer.record(POST, state.incoming)
    service = CoverageStreamService(capture)
    initial = create(service)
    assert service.create(CONTEXT, initial.plan.request) == initial
    first = service.advance(CONTEXT, incoming(initial))
    assert first.status == "advanced" and first.state.position.source.revision == 1
    assert first.state.position.covered_until == NOW + timedelta(seconds=40)
    assert first.step.fragment.locally_complete
    assert service.advance(CONTEXT, first.step.request).status == "duplicate"
    second = CoverageStreamService(capture).advance(
        CONTEXT, incoming(service.exact(initial.plan.request.id))
    )
    assert second.state.position.covered_until == NOW + timedelta(seconds=55)
    assert second.state.position.source.revision == 2 and not second.state.position.has_unknown
    before = counts(service)
    idle = service.advance(CONTEXT, incoming(second.state))
    assert (
        idle.status == "waiting_source" and idle.state == second.state and counts(service) == before
    )
    next_source(state, 70)
    final = service.advance(CONTEXT, incoming(service.exact(initial.plan.request.id)))
    assert (
        final.state.position.revision == 3
        and final.state.position.covered_until == initial.plan.request.query.end_at
    )
    assert (
        not final.state.position.quota_usage_available
        and not final.state.position.source_prefix_complete
    )
    assert not final.state.position.requires_rebuild
    before = counts(service)
    assert service.advance(CONTEXT, incoming(final.state)).status == "window_reached"
    assert counts(service) == before
    assert service.advance(CONTEXT, first.step.request).state == first.state


def test_stream_progress_and_fragment_rollback_together(fragments, monkeypatch):
    capture, state = fragments
    service = CoverageStreamService(capture)
    initial = create(service)
    before = counts(service)

    def fail(*args):
        raise RuntimeError("interrupted stream append")

    request = incoming(initial)
    with monkeypatch.context() as patch:
        patch.setattr(CoverageStreamRepository, "append_step", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            service.advance(CONTEXT, request)
    assert service.exact(initial.plan.request.id) == initial and counts(service) == before
    retry = service.advance(CONTEXT, request)
    assert retry.status == "advanced" and retry.state.position.has_unknown
    assert tuple(a - b for a, b in zip(counts(service), before, strict=True)) == (0, 1, 1, 2, 2, 2)


def test_stream_checked_prefix_skips_prior_source_and_keeps_midsegment_time_bounds(fragments):
    capture, state = fragments
    service = CoverageStreamService(capture)
    config = service.coverage.configuration
    prefixes = SourcePrefixService(
        service.sessions,
        service.coverage.attestations,
        configuration=config.trace,
        clock=service.coverage.clock,
    )
    prefix = prefixes.advance(
        CONTEXT,
        AdvanceSourcePrefix(
            id=uuid4(), expected_configuration_fingerprint=config.trace.fingerprint, limit=1
        ),
    ).reference()
    initial = create(service, start=45, end=55, prefix=prefix)
    assert initial.position.source.revision == 1
    result = service.advance(CONTEXT, incoming(initial))
    assert result.state.position.revision == 1 and result.state.position.source.revision == 2
    assert result.step.fragment.start_at == NOW + timedelta(seconds=45)
    assert result.step.fragment.end_at == NOW + timedelta(seconds=55)
    with pytest.raises(DomainError, match="binding differs"):
        create(
            service, start=45, end=55, prefix=prefix.model_copy(update={"fingerprint": "0" * 64})
        )


def test_late_source_advances_sequence_but_never_claims_new_time_or_erases_rebuild(fragments):
    capture, state = fragments
    service = CoverageStreamService(capture)
    initial = create(service, end=120)
    first = service.advance(CONTEXT, incoming(initial))
    second = service.advance(CONTEXT, incoming(first.state))
    next_source(state, 50)
    before = counts(service)
    late = service.advance(CONTEXT, incoming(second.state))
    assert late.step.fragment is None and late.state.position.source.revision == 3
    assert late.state.position.covered_until == second.state.position.covered_until
    assert late.state.position.requires_rebuild and late.state.position.has_unknown
    assert tuple(a - b for a, b in zip(counts(service), before, strict=True)) == (0, 1, 0, 1, 1, 1)


def test_stream_concurrency_cas_and_database_plan_journal_guards(fragments):
    capture, state = fragments
    service = CoverageStreamService(capture)
    if service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL concurrency and trigger enforcement")
    initial = create(service)
    before = counts(service)
    barrier = Barrier(2)

    def run(_):
        barrier.wait(timeout=5)
        try:
            return service.advance(CONTEXT, incoming(initial)).status
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, range(2))) == ["CONFLICT", "advanced"]
    assert tuple(a - b for a, b in zip(counts(service), before, strict=True)) == (0, 1, 1, 2, 2, 2)
    for statement in (
        update(CoverageStreamRow).values(canonical_plan="{}"),
        update(CoverageStreamRow).values(revision=CoverageStreamRow.revision + 1),
        update(CoverageStreamStepRow).values(fingerprint="0" * 64),
        text("TRUNCATE usage_coverage_streams CASCADE"),
        text("TRUNCATE usage_coverage_stream_steps"),
    ):
        with service.sessions() as db, pytest.raises(DBAPIError):
            db.execute(statement)
    with pytest.raises(RuntimeError, match="history prevents downgrade"):
        command.downgrade(Config("alembic.ini"), "0060")
    command.check(Config("alembic.ini"))


def test_unfinished_stream_protects_next_source_anchor_until_window_is_captured(fragments):
    capture, state = fragments
    state.writer.record(POST, state.incoming)
    service = CoverageStreamService(capture)
    config = service.coverage.configuration.trace
    source = UsageArchiveHeadQuery(agent_id=config.agent_id, node_id=config.node_id)

    def requirement():
        with service.sessions() as db:
            return recording_source_requirements_in_transaction(
                db, source, deadline=monotonic() + 10
            ).earliest_required_seq

    original = requirement()
    initial = create(service, end=55)
    assert requirement() == min(x for x in (original, 3) if x is not None)
    first = service.advance(CONTEXT, incoming(initial))
    with service.sessions() as db:
        assert stream_source_floor(db, config, first.state.position.source) == 7
    assert requirement() == min(x for x in (original, 7) if x is not None)
    second = service.advance(CONTEXT, incoming(first.state))
    assert second.state.position.covered_until == second.state.plan.request.query.end_at
    assert requirement() == original


def test_stream_registration_and_advancement_hold_shared_retirement_gate(fragments, monkeypatch):
    capture, _ = fragments
    service = CoverageStreamService(capture)
    if service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL transaction gates")
    original = service._event
    checked = []

    def guarded(*args):
        with service.sessions() as db, pytest.raises(DomainError) as error:
            RetentionRepository(db).lock_pending_sources(shared=False)
        assert error.value.code == "RETRYABLE_DATABASE_ERROR"
        checked.append(True)
        return original(*args)

    with monkeypatch.context() as patch:
        patch.setattr(service, "_event", guarded)
        initial = create(service)
        service.advance(CONTEXT, incoming(initial))
    assert len(checked) == 2


def test_stream_prefix_matches_original_replay_then_checkpoints_without_raw_packets(fragments):
    capture, _ = fragments
    service = CoverageStreamService(capture)
    initial = create(service, end=55)
    first = service.advance(CONTEXT, incoming(initial))
    second = service.advance(CONTEXT, incoming(first.state))
    config = service.coverage.configuration.trace
    assert second.state.position.max_observed_at == NOW + timedelta(seconds=55)
    original = SourcePrefixService(
        service.sessions,
        service.coverage.attestations,
        configuration=config,
        clock=service.coverage.clock,
    ).advance(
        CONTEXT,
        AdvanceSourcePrefix(
            id=uuid4(),
            expected_configuration_fingerprint=config.fingerprint,
            limit=2,
        ),
    )
    with service.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    statements = []

    def queried(conn, cursor, statement, *args):
        statements.append(statement)

    engine = service.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", queried)
    try:
        request = AdvanceSourcePrefix(
            id=uuid4(),
            expected_configuration_fingerprint=config.fingerprint,
            limit=2,
        )
        prefixes = StreamSourcePrefixService(service)
        saved = prefixes.advance(CONTEXT, initial.plan.request.id, request)
        assert saved.proofs == original.proofs
        assert saved.max_observed_at == original.max_observed_at
        assert prefixes.advance(CONTEXT, initial.plan.request.id, request) == saved
    finally:
        event.remove(engine, "before_cursor_execute", queried)
    assert not any("FROM agent_messages" in statement for statement in statements)
