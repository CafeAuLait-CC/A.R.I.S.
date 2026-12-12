"""Exact boundaries inherit genuine verification and never lower its time bound."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep

import pytest
from sqlalchemy import event, text

from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.lyra.coverage_stream_schemas import StreamSourceCursor
from aris.modules.lyra.source_prefix_boundary import capture_source_boundary_in_transaction
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_attestation_repo import TraceAttestationRepository
from tests.test_source_prefix_checkpoints import (
    acceptance,
    admin_state,
    derivations,
    history_state,
    incoming,
    ledger,
    open_reference,
    partition_recording,
    post_remaining,
    prefix_service,
    sizes,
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


def original_prefix(state, *, predecessor=False):
    writer, closed, (app, _, _) = state
    writer.accept_and_record(POST, open_reference(app, closed))
    post_remaining(writer, closed)
    service = prefix_service(writer)
    previous = service.advance(POST, incoming(service, limit=1)) if predecessor else None
    covering = service.advance(POST, incoming(service, previous=previous, limit=2))
    return service, covering, StreamSourceCursor.of(covering.proofs[0])


def capture(service, target):
    with service.sessions.begin() as db:
        return capture_source_boundary_in_transaction(
            db, service.configuration, target, service.clock()
        )


def test_verified_subset_keeps_conservative_maximum_and_never_reads_original_packets(
    stable_recording,
):
    service, covering, target = original_prefix(stable_recording)
    before = sizes(service)
    statements = []
    engine = service.sessions.kw["bind"]

    def observe(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.upper())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        boundary = capture(service, target)
        assert capture(service, target) == boundary
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert boundary is not None and boundary.proofs == covering.proofs[:1]
    assert boundary.reference().through_revision == target.revision
    assert boundary.max_observed_at == covering.max_observed_at
    assert boundary.request.previous == covering.request.previous
    assert sizes(service) == tuple(n + 1 for n in before)
    assert service.exact(covering.request.id) == covering
    assert not any("AGENT_MESSAGES" in sql or "USAGE_TRACE_RECORDS" in sql for sql in statements)
    with service.sessions() as db:
        assert SourcePrefixRepository(db).latest(service.configuration, target.revision) == boundary
        # The covering maximum may include later hazards. Never claim a smaller
        # maximum just because this newly saved boundary ends earlier.
        assert (
            SourcePrefixRepository(db).eligible(
                service.configuration, covering.max_observed_at, target.revision
            )
            is None
        )


def test_missing_or_changed_original_event_never_authorizes_a_new_boundary(
    stable_recording, monkeypatch
):
    service, covering, target = original_prefix(stable_recording)
    before = sizes(service)
    with service.sessions() as db:
        original = db.get(DomainEvent, str(covering.event_id))
        fields = {c.name: getattr(original, c.name) for c in DomainEvent.__table__.c}
    for changes in (
        None,
        {"actor": "untrusted-producer"},
        {"event_version": 2},
        {"aggregate_version": 2},
        {"causation_id": str(target.id)},
        {"payload": {**fields["payload"], "source_deletion_enabled": 0}},
    ):
        with service.sessions.begin() as db, monkeypatch.context() as patch:
            get = db.get
            changed = DomainEvent(**{**fields, **changes}) if changes is not None else None
            patch.setattr(
                db,
                "get",
                lambda model, id, changed=changed, get=get, **kw: (
                    changed if model is DomainEvent else get(model, id, **kw)
                ),
            )
            with pytest.raises(DomainError) as error:
                capture_source_boundary_in_transaction(
                    db, service.configuration, target, service.clock()
                )
            assert error.value.code == "DEPENDENCY_UNAVAILABLE"
    assert sizes(service) == before


def test_missing_attestation_or_predecessor_and_different_tail_stay_protected(
    stable_recording, monkeypatch
):
    service, covering, target = original_prefix(stable_recording, predecessor=True)
    before = sizes(service)
    with monkeypatch.context() as patch:
        patch.setattr(SourcePrefixRepository, "covering", lambda *args: None)
        assert capture(service, target) is None
    with monkeypatch.context() as patch:
        patch.setattr(TraceAttestationRepository, "at_revisions", lambda *args: {})
        with pytest.raises(DomainError, match="attestation differs"):
            capture(service, target)
    get = SourcePrefixRepository.get
    with monkeypatch.context() as patch:
        patch.setattr(
            SourcePrefixRepository,
            "get",
            lambda self, id: None if id == covering.request.previous.id else get(self, id),
        )
        with pytest.raises(DomainError, match="predecessor differs"):
            capture(service, target)
    assert capture(service, target.model_copy(update={"fingerprint": "0" * 64})) is None
    assert sizes(service) == before
    boundary = capture(service, target)
    assert boundary is not None and boundary.request.previous == covering.request.previous


def test_boundary_failure_rolls_back_checkpoint_event_outbox_and_audit(
    stable_recording, monkeypatch
):
    service, _, target = original_prefix(stable_recording)
    before = sizes(service)
    append = SourcePrefixRepository.append

    def interrupted(self, value):
        append(self, value)
        self.session.flush()
        raise RuntimeError("boundary append interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(SourcePrefixRepository, "append", interrupted)
        with pytest.raises(RuntimeError, match="append interrupted"):
            capture(service, target)
    assert sizes(service) == before
    assert capture(service, target) is not None


def test_native_two_captures_share_one_real_boundary(stable_recording):
    service, _, target = original_prefix(stable_recording)
    engine = service.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires native source-prefix advisory locks")
    before = sizes(service)
    entered, release, second_started = Event(), Event(), Event()
    second_pid = []

    def second_capture():
        with service.sessions.begin() as db:
            second_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            second_started.set()
            return capture_source_boundary_in_transaction(
                db, service.configuration, target, service.clock()
            )

    def pause(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO usage_source_prefix_checkpoints"):
            entered.set()
            assert release.wait(5)

    event.listen(engine, "before_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(capture, service, target)
            try:
                assert entered.wait(5)
                second = pool.submit(second_capture)
                assert second_started.wait(2)
                deadline = monotonic() + 2
                while monotonic() < deadline:
                    with service.sessions() as db:
                        waiting = db.scalar(
                            text("SELECT wait_event FROM pg_stat_activity WHERE pid=:pid"),
                            {"pid": second_pid[0]},
                        )
                    if waiting == "advisory":
                        break
                    sleep(0.02)
                assert waiting == "advisory" and not second.done()
            finally:
                release.set()
            assert first.result(timeout=5) == second.result(timeout=5)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", pause)
    assert sizes(service) == tuple(n + 1 for n in before)
