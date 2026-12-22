"""Original producer/closed-source chain, never a mocked disposal authorization."""

import os
from datetime import datetime, timedelta
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import JSON, LargeBinary, String, cast, event, func, select, text

from aris.apps.composition.enqueued_log_retention import (
    PRIMARY,
    EnqueuedLogRetention,
    original_chain,
)
from aris.apps.composition.lyra import build_lyra_components
from aris.apps.ops.weekly_retention import WeeklyRetentionConfig
from aris.core.audit import AuditEntry
from aris.core.child_log_service import ACTION, COMPLETE
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.relay.schemas import EventSelector
from aris.modules.lyra.residency_segments import ResidencySegmentQuery
from aris.modules.lyra.segment_store_schemas import RecordResidencySegments
from aris.modules.lyra.trace_attestation_schemas import TraceAttestationRequest
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConsumeContext,
    UsageTraceConsumeRequest,
)
from aris.modules.vega import service as vega_service
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from tests.test_administration import NOW
from tests.test_heartbeat import beat, heartbeat
from tests.test_historical_usage_facts import owner, ownership
from tests.test_resource_telemetry import put, resource_batch
from tests.test_stable_recording_worker import stable_config
from tests.test_trace_capsule_retirement import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    partition_recording,
    source_weekly_recording,
    verified_week,
)
from tests.test_trace_capsule_retirement import (
    on_time_weekly_recording as first_recording,
)
from tests.test_usage_ledger import POST
from tests.trace_capsule_budget_fixture import closed_budget_capsules

__all__ = [
    "admin_state",
    "derivations",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "first_recording",
    "partition_recording",
    "source_weekly_recording",
    "verified_week",
]


pytestmark = pytest.mark.parametrize(
    "verified_week",
    [
        {
            "seed_received_seconds": 7000,
            "health_scan_ticks": 16,
            "prefix_proofs_per_tick": 8,
            "weekly_ticks": 256,
        }
    ],
    indirect=True,
)


@pytest.fixture
def on_time_weekly_recording(first_recording, monkeypatch, request):
    # The old fixture intentionally pins the first source of its first plan.
    # Add a separate actual old run through ingress and the original producer;
    # do not remove that pin or fabricate a completed/header row for a positive.
    state = first_recording
    runtime = stable_config(state).model_copy(update={"source_limit": 64})
    original_source = state[0].evidence.records.configuration
    source = UsageArchiveHeadQuery(
        agent_id=original_source.agent_id, node_id=original_source.node_id
    )
    head = VegaUsageArchive(state[0].sessions).head(source).highest_committed_seq
    receipt = NOW + timedelta(seconds=7000)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return receipt.astimezone(tz) if tz else receipt.replace(tzinfo=None)

    with monkeypatch.context() as patch:
        patch.setattr(vega_service, "datetime", Clock)
        seq = head
        # The second complete run is the target. A later third run fills the
        # original128-entry index segment, while its own tail remains protected.
        for sample_count, offset in ((104, 250), (284, 2000)):
            for index in range(sample_count + 1):
                at = NOW + timedelta(seconds=offset + 15 * index)
                seq += 1
                resource = resource_batch(seq=seq, observed_at=at)
                if index < sample_count:
                    resource = ownership(resource, [owner(username="linux-user")])
                else:
                    resource["resources"]["compute"].update(reported_processes=0, gpus=[])
                resource["sent_at"] = receipt.isoformat()
                assert put(state[2][4], resource).status_code == 200
                seq += 1
                assert (
                    beat(
                        state[2][4],
                        heartbeat(seq=seq, observed_at=at.isoformat(), sent_at=receipt.isoformat()),
                    ).status_code
                    == 200
                )
    state[4]["now"] = receipt + timedelta(seconds=1)
    graph = build_lyra_components(state[0].sessions, runtime, clock=lambda: state[4]["now"])

    def posting_clock():
        state[4]["now"] += timedelta(microseconds=1)
        return state[4]["now"]

    graph.pump.jobs.stable_recorder.ledger.clock = posting_clock
    diagnostic_code = getattr(request, "param", None)
    original_dispatch = graph.pump.plans.dispatch_in_transaction
    injected = False

    def actual_failure(*args, **kwargs):
        nonlocal injected
        if diagnostic_code is not None and not injected:
            injected = True
            raise DomainError(diagnostic_code, "Controlled original producer failure", 503)
        return original_dispatch(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(graph.pump.plans, "dispatch_in_transaction", actual_failure)
        for _ in range(256):
            outcome = graph.run_once()
            assert not outcome["failures"], outcome
            if diagnostic_code is not None:
                state[4]["now"] += timedelta(seconds=1)
    assert injected is (diagnostic_code is not None)
    # The original fixture also has a separate explicitly registered consumer.
    # Advance it through the same real old input, preserving its normal anchor,
    # so it does not legitimately pin the entire newly appended old source.
    records = state[0].evidence.records
    while records.position().after_seq < seq:
        consumed = records.consume(
            UsageTraceConsumeContext(request_id="enqueued-old-peer"),
            UsageTraceConsumeRequest(
                id=uuid4(),
                expected_configuration_fingerprint=records.configuration.fingerprint,
                expected_revision=records.position().revision,
                through_seq=seq,
                limit=128,
            ),
        )
        record = records.exact(consumed.id)
        source_proof = (
            state[0]
            .evidence.attestations.record(
                UsageTraceConsumeContext(request_id="enqueued-peer-source"),
                TraceAttestationRequest(
                    id=uuid4(),
                    record_id=record.request.id,
                    expected_record_fingerprint=record.fingerprint,
                    source_cutoff=state[4]["now"],
                ),
            )
            .attestation
        )
        state[0].evidence.segments.record(
            POST,
            RecordResidencySegments(
                id=uuid4(),
                source=ResidencySegmentQuery(
                    attestation_id=source_proof.request.id,
                    expected_attestation_fingerprint=source_proof.fingerprint,
                ),
            ),
        )
    return state


def prepared(state, monkeypatch, original_recording):
    schedules, definition, producer, clock, capsules = closed_budget_capsules(
        state, monkeypatch, original_recording
    )
    method = stable_config(original_recording).method
    owner = EnqueuedLogRetention(
        schedules.sessions,
        tuple(capsules.traces.plans.values()),
        layout_method=method,
        enabled=True,
        clock=schedules.clock,
    )
    assert owner.discover() == 1
    key = next(iter(owner.pending))
    plan, scope, _ = owner.pending[key]
    # Reconstruct all candidates only after releasing the inventory transaction.
    from aris.apps.composition import enqueued_log_retention as logs

    inventory_sessions = []
    facts = owner.core.facts
    chain = logs.original_layout_chain

    def capture(db, *args, **kwargs):
        assert db.in_transaction()
        inventory_sessions.append(db)
        return facts(db, *args, **kwargs)

    def outside_transaction(*args):
        assert len(inventory_sessions) == 2
        assert inventory_sessions[0] is inventory_sessions[1]
        assert not inventory_sessions[0].in_transaction()
        return chain(*args)

    with monkeypatch.context() as patch:
        patch.setattr(owner.core, "facts", capture)
        patch.setattr(logs, "original_layout_chain", outside_transaction)
        candidates = owner.candidates(scope, plan)
    assert candidates, "Full original mutable attempt/plan chains must exist"
    assert owner.reader is not None
    refs = {c.reference.layout_key: c.reference for c in candidates}
    with schedules.sessions.begin() as db:
        approved = owner.reader.disposed_layouts_in_transaction(
            db, owner.proofs[key], tuple(refs.values())
        )
    assert approved, "Never relax the true closed-source/plan domain closure for a fixture"
    return schedules, definition, producer, clock, capsules, owner, key, scope, candidates, approved


def exact_text_bytes(db, model, key, ids):
    values = []
    for column in model.__table__.c:
        if isinstance(column.type, (String, JSON)):
            amount = (
                func.octet_length(cast(column, String))
                if db.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )
            values.append(func.coalesce(amount, 0))
    return int(db.scalar(select(func.coalesce(func.sum(sum(values)), 0)).where(key.in_(ids))) or 0)


def test_original_versions_source_and_expiry_preserve_parents(
    verified_week, monkeypatch, on_time_weekly_recording, record_property
):
    schedules, definition, _, _, _, owner, key, scope, candidates, approved = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    config = WeeklyRetentionConfig(database_url="sqlite+pysqlite:///fixture", plans=(definition,))
    assert not config.enqueued_progress_logs_enabled
    assert "enqueued_progress" not in config.model_dump_json()
    with pytest.raises(ValueError):
        EnqueuedLogRetention(schedules.sessions, owner.plans, enabled=True, clock=schedules.clock)
    with schedules.sessions.begin() as db:
        good = next(c for c in candidates if c.reference.layout_key in approved)
        assert not owner.reader.disposed_layouts_in_transaction(
            db, owner.proofs[key], (good.reference.model_copy(update={"run_id": "0" * 64}),)
        )
        assert not owner.reader.disposed_layouts_in_transaction(
            db,
            owner.proofs[key],
            (good.reference.model_copy(update={"source_record_ids": (uuid4(),)}),),
        )
        from aris.modules.lyra.enqueued_log_reader import ClosedEnqueuedLogReader

        backwards = good.reference.model_copy(
            update={"plan_sources": tuple(reversed(good.reference.plan_sources))}
        )
        assert not owner.reader.disposed_layouts_in_transaction(db, owner.proofs[key], (backwards,))
        wrong_method = owner.method.model_copy(
            update={"max_intervals": owner.method.max_intervals + 1}
        )
        assert not ClosedEnqueuedLogReader(
            owner.plans, wrong_method
        ).disposed_layouts_in_transaction(db, owner.proofs[key], (good.reference,))
        before = tuple(
            (str(e.event_id), e.payload)
            for e in db.scalars(
                select(DomainEvent)
                .where(DomainEvent.event_type != PRIMARY)
                .order_by(DomainEvent.event_id)
            )
        )
    positive = tuple(c for c in candidates if c.reference.layout_key in approved)
    assert len(positive) > 32, "Need actual >32 eligible attempts for restart, never copied IDs"
    chosen = positive + tuple(c for c in candidates if c not in positive)
    owner.pending[key] = (owner.pending[key][0], scope, chosen)
    event_ids = tuple(str(c.group.primary.event.event_id) for c in positive)
    audit_ids = tuple(str(c.group.primary.audit.id) for c in positive)
    with schedules.sessions() as db:
        original_bytes = exact_text_bytes(db, DomainEvent, DomainEvent.event_id, event_ids)
        original_bytes += exact_text_bytes(db, AuditEntry, AuditEntry.id, audit_ids)
        original_bytes += exact_text_bytes(db, OutboxEntry, OutboxEntry.event_id, event_ids)
    first = owner.run_once()
    assert first["state"] == "ready" and first["groups"] == 32, first
    # Receipt covers exactly locked/deleted original versions. The earlier
    # plan/audit and accepted source facts are still genuine retained parents.
    with schedules.sessions.begin() as db:
        assert owner.core.expire(db, scope, tuple(c.group for c in positive[:32])) == 0
    restarted = EnqueuedLogRetention(
        schedules.sessions,
        owner.plans,
        layout_method=owner.method,
        enabled=True,
        clock=schedules.clock,
    )
    assert restarted.discover() == 1
    removed = first["groups"]
    owner = restarted
    for _ in range(32):
        outcome = owner.run_once()
        assert outcome["state"] in {"ready", "completed"}, outcome
        removed += outcome["groups"]
        if outcome["state"] == "completed":
            break
    assert removed == len(positive)
    with schedules.sessions() as db:
        after = tuple(
            (str(e.event_id), e.payload)
            for e in db.scalars(
                select(DomainEvent)
                .where(DomainEvent.event_type != PRIMARY)
                .order_by(DomainEvent.event_id)
            )
        )
        assert not db.scalar(
            select(DomainEvent.event_id).where(DomainEvent.event_id.in_(event_ids)).limit(1)
        )
        assert not db.scalar(select(AuditEntry.id).where(AuditEntry.id.in_(audit_ids)).limit(1))
        receipts = tuple(
            db.scalars(
                select(AuditEntry.id).where(
                    AuditEntry.target == str(scope.id), AuditEntry.action.in_((ACTION, COMPLETE))
                )
            )
        )
        receipt_bytes = exact_text_bytes(db, AuditEntry, AuditEntry.id, receipts)
    assert after == before
    record_property("actual_retired_normal_children", removed)
    record_property("gross_original_rows", removed * 3)
    record_property("new_receipt_rows", len(receipts))
    record_property("net_rows", removed * 3 - len(receipts))
    record_property("original_json_text_bytes", original_bytes)
    record_property("new_receipt_json_text_bytes", receipt_bytes)
    record_property("net_json_text_bytes", original_bytes - receipt_bytes)
    assert owner.run_once() == {"state": "idle"} and owner.next_due_at() is None
    restarted = EnqueuedLogRetention(
        schedules.sessions,
        owner.plans,
        layout_method=owner.method,
        enabled=True,
        clock=schedules.clock,
    )

    def no_inventory(*args, **kwargs):
        raise AssertionError("Completed/idle scope must not reinventory original Core metadata")

    with monkeypatch.context() as patch:
        patch.setattr(restarted, "candidates", no_inventory)
        patch.setattr(restarted.core, "facts", no_inventory)
        assert restarted.discover() == 0 and restarted.run_once() == {"state": "idle"}


def test_wrong_chain_reference_scope_and_atomic_failures_keep_originals(
    verified_week, monkeypatch, on_time_weekly_recording
):
    from sqlalchemy.exc import DBAPIError

    from aris.core.child_log_schemas import ChildLogVersionRange

    schedules, _, _, clock, _, owner, key, scope, candidates, approved = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    candidate = next(c for c in candidates if c.reference.layout_key in approved)
    group = candidate.group
    with schedules.sessions() as db:
        facts, rejected = owner.core.facts(db, scope, ids=(candidate.reference.layout_key,))
        assert not rejected
        from aris.core.child_log_service import original_pairs

        _, ambiguous = original_pairs(
            [f.event for f in facts],
            [f.audit for f in facts] + [facts[0].audit.model_copy(update={"id": uuid4()})],
        )
        assert candidate.reference.layout_key in ambiguous
        anchors = tuple(f for f in group.parents if f.event.event_type == owner.policy.anchor_type)
        from collections import Counter

        import aris.apps.composition.enqueued_log_retention as concrete

        payload_ids = {
            id(f.event.payload)
            for f in (*facts, *anchors)
            if f.event.event_type in (*owner.policy.parent_types, owner.policy.anchor_type)
        }
        encoded_parent_counts = Counter()
        original_dumps = concrete.json.dumps

        def counted_parent_json(value, *args, **kwargs):
            if id(value) in payload_ids:
                encoded_parent_counts[id(value)] += 1
            return original_dumps(value, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(concrete.json, "dumps", counted_parent_json)
            assert original_chain(candidate.reference.layout_key, facts, anchors, (), scope)
        assert set(encoded_parent_counts) == payload_ids
        assert all(n == 1 for n in encoded_parent_counts.values())

        # Removing an unretired middle attempt or parent version must pin, even
        # though all domain leaf rows have genuinely exited.
        middle = next(
            f for f in facts if f.event.event_type == PRIMARY and f.event.aggregate_version == 2
        )
        assert not original_chain(
            candidate.reference.layout_key,
            tuple(f for f in facts if f != middle),
            anchors,
            (),
            scope,
        )
        middle_parent = next(
            f
            for f in facts
            if f.event.event_type in owner.policy.parent_types and f.event.aggregate_version == 2
        )
        assert not original_chain(
            candidate.reference.layout_key,
            tuple(f for f in facts if f != middle_parent),
            anchors,
            (),
            scope,
        )
        first = min(
            (f for f in facts if f.event.event_type == PRIMARY),
            key=lambda f: f.event.aggregate_version,
        )
        wrong_plan_version = max(
            f.event.aggregate_version
            for f in facts
            if f.event.event_type == "lyra.usage.stable_plan.dispatched"
        )
        assert wrong_plan_version != first.event.payload["plan_version"]
        forged = first.model_copy(
            update={
                "event": first.event.model_copy(
                    update={
                        "payload": dict(first.event.payload, plan_version=wrong_plan_version),
                    }
                )
            }
        )
        assert not original_chain(
            candidate.reference.layout_key,
            tuple(forged if f == first else f for f in facts),
            anchors,
            (),
            scope,
        )
        wrong_receipt = ChildLogVersionRange(
            aggregate_id=candidate.reference.layout_key,
            first_version=1,
            last_version=1,
            parent_fingerprint="0" * 64,
        )
        assert not original_chain(
            candidate.reference.layout_key, facts, anchors, (wrong_receipt,), scope
        )

    def counts():
        with schedules.sessions() as db:
            return tuple(
                db.scalar(select(func.count()).select_from(model))
                for model in (DomainEvent, AuditEntry, OutboxEntry)
            )

    same_parents = tuple(
        c.group for c in candidates if c.reference.layout_key == candidate.reference.layout_key
    )[:2]
    assert len(same_parents) == 2
    payload_ids = {id(f.event.payload) for f in group.parents}
    encoded_parent_counts.clear()
    with schedules.sessions() as db:
        with monkeypatch.context() as patch:
            patch.setattr(concrete.json, "dumps", counted_parent_json)
            assert owner.core.expire(db, scope, same_parents) == 2
        assert set(encoded_parent_counts) == payload_ids
        assert all(n == 1 for n in encoded_parent_counts.values())
        db.rollback()
    before = counts()
    with pytest.raises(DomainError):
        with schedules.sessions.begin() as db:
            owner.core.expire(
                db, scope.model_copy(update={"policy_fingerprint": "0" * 64}), (group,)
            )
    assert counts() == before

    def interrupt(conn, cursor, statement, *unused):
        if statement.lower().startswith("delete from domain_events"):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Controlled atomic interruption", 503)

    engine = schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(DomainError):
            with schedules.sessions.begin() as db:
                owner.core.expire(db, scope, (group,))
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert counts() == before
    with schedules.sessions.begin() as db:
        db.execute(
            text(
                "CREATE TABLE enqueued_test_reference(id integer PRIMARY KEY,"
                "event_id varchar(36) REFERENCES domain_events(event_id))"
            )
        )
        db.execute(
            text("INSERT INTO enqueued_test_reference VALUES(1,:id)"),
            {"id": str(group.primary.event.event_id)},
        )
    try:
        with pytest.raises(DBAPIError):
            with schedules.sessions.begin() as db:
                owner.core.expire(db, scope, (group,))
        assert counts() == before
    finally:
        with schedules.sessions.begin() as db:
            db.execute(text("DROP TABLE enqueued_test_reference"))
    with schedules.sessions() as db:
        source = group.primary.event
        db.add(
            DomainEvent(
                event_id=str(uuid4()),
                event_type="test.retained_child",
                event_version=1,
                aggregate_type="test",
                aggregate_id="kept",
                aggregate_version=1,
                occurred_at=source.occurred_at,
                recorded_at=source.recorded_at,
                actor="test",
                correlation_id="test",
                causation_id=str(source.event_id),
                payload={},
            )
        )
        db.flush()
        assert not owner.core.removable_groups(db, (group,))
        db.rollback()
    from aris.core.access.models import User
    from aris.core.notifications.models import NotificationOutbox
    from aris.core.relay.models import EventPublication

    parent = group.parents[0]
    # Parent publication remains a conservative pin; a legal parent-only
    # notification reference is preserved and is not a child disposal FK.
    with schedules.sessions() as db:
        db.get(OutboxEntry, str(parent.event.event_id)).published_at = schedules.clock()
        db.flush()
        assert not owner.core.removable_groups(db, (group,))
        db.rollback()
    with schedules.sessions() as db:
        db.add(
            EventPublication(
                event_id=str(group.primary.event.event_id),
                event_fingerprint=group.primary.target.event_fingerprint,
                registry_fingerprint="b" * 64,
                subscriber_count=1,
                created_at=schedules.clock(),
            )
        )
        db.flush()
        assert not owner.core.removable_groups(db, (group,))
        db.rollback()
    for parent_only in (False, True):
        with schedules.sessions() as db:
            selected = parent.event.event_id if parent_only else group.primary.event.event_id
            notice = NotificationOutbox(
                id=str(uuid4()),
                event_id=str(selected),
                recipient_user_id=db.scalar(select(User.id).limit(1)),
                provider="fixture",
                namespace="fixture",
                external_id="fixture",
                template_id="fixture",
                template_fingerprint="a" * 64,
                content={},
                fingerprint="b" * 64,
                dedupe_sha256="c" * 64,
                state="queued",
                request_id="fixture",
                attempts=0,
                available_at=schedules.clock(),
                created_at=schedules.clock(),
                completed_at=None,
                lease_token=None,
                lease_expires_at=None,
                last_attempt_id=None,
                last_error_code=None,
            )
            db.add(notice)
            db.flush()
            if parent_only:
                assert owner.core.removable_groups(db, (group,)) == (group,)
                assert owner.core.expire(db, scope, (group,)) == 1
                assert db.get(DomainEvent, str(parent.event.event_id)) is not None
                assert db.get(NotificationOutbox, notice.id) is not None
            else:
                assert not owner.core.removable_groups(db, (group,))
            db.rollback()
    # Fixed typed source fields must never secretly name the child being
    # removed, even when a caller supplies internally matching event/audit DTOs.
    plan_parent = next(f for f in group.parents if f.event.event_type in owner.policy.parent_types)
    payload = {**plan_parent.event.payload, "source_record_id": str(group.primary.event.event_id)}
    bad_parent = plan_parent.model_copy(
        update={
            "event": plan_parent.event.model_copy(
                update={"payload": payload, "causation_id": group.primary.event.event_id}
            ),
            "audit": plan_parent.audit.model_copy(update={"changes": payload}),
        }
    )
    bad_group = group.model_copy(
        update={"parents": tuple(bad_parent if f == plan_parent else f for f in group.parents)}
    )
    with pytest.raises(DomainError):
        with schedules.sessions.begin() as db:
            owner.core.expire(db, scope, (bad_group,))
    with monkeypatch.context() as patch:
        patch.setattr(
            owner.core, "subscribers", lambda: (EventSelector(event_type=PRIMARY, event_version=1),)
        )
        with schedules.sessions() as db:
            assert not owner.core.removable_groups(db, (group,))
    with schedules.sessions.begin() as db:
        assert owner.core.expire(db, scope, (group,)) == 1
    with schedules.sessions() as db:
        receipt = db.scalar(
            select(AuditEntry).where(
                AuditEntry.action == ACTION, AuditEntry.target == str(scope.id)
            )
        )
        assert receipt is not None
        receipt.actor = "another-owner"
        db.flush()
        with pytest.raises(DomainError):
            owner.core.retired_versions(db, scope)
        db.rollback()
        receipt = db.get(AuditEntry, receipt.id)
        broken = {**receipt.changes, "scope_fingerprint": "0" * 64}
        receipt.changes = broken
        db.flush()
        with pytest.raises(DomainError):
            owner.core.retired_versions(db, scope)
        db.rollback()
    # An invented receipt has neither the canonical owner binding nor a valid
    # exact-range/count proof. It is never a substitute for a missing version.
    with schedules.sessions() as db:
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor="test",
                action=ACTION,
                target=str(scope.id),
                request_id=str(scope.id),
                recorded_at=clock["now"],
                changes={
                    "aggregate_id": scope.aggregate_id,
                    "policy_fingerprint": owner.policy.fingerprint,
                    "version_receipt": "{}",
                },
            )
        )
        db.flush()
        with pytest.raises(DomainError):
            owner.core.retired_versions(db, scope)
        db.rollback()

    latest = owner.candidates(scope, owner.pending[key][0])
    eligible = tuple(c for c in latest if c.reference.layout_key in approved)
    assert eligible
    owner.pending[key] = (
        owner.pending[key][0],
        scope,
        eligible + tuple(c for c in latest if c not in eligible),
    )

    # The actual owner remains bounded when a due batch cannot commit; no
    # retries happen after the third persisted failure without new scope work.
    def fail_batch(*args, **kwargs):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Controlled due-batch failure", 503)

    with monkeypatch.context() as patch:
        patch.setattr(owner.core, "expire", fail_batch)
        for number in (1, 2, 3):
            outcome = owner.run_once()
            assert outcome["state"] == ("failed" if number == 3 else "waiting"), outcome
            if number < 3:
                clock["now"] += timedelta(seconds=31)
        assert owner.failed_count() == 1 and owner.next_due_at() is None
        assert owner.run_once() == {"state": "idle"}
    with pytest.raises(DomainError, match="scope changed"):
        owner.retry_scope(scope.id, "0" * 64)
    recovered = owner.retry_scope(scope.id, scope.fingerprint)
    assert owner.discover() == 1 and str(recovered.id) in owner.pending
    removed = 0
    for _ in range(64):
        outcome = owner.run_once()
        assert outcome["state"] in {"ready", "completed"}, outcome
        removed += outcome["groups"]
        if outcome["state"] == "completed":
            break
    else:
        pytest.fail("Recovered original enqueued scope did not finish its finite inventory")
    assert removed > 0
    with schedules.sessions() as db:
        assert owner.core.failure_count(db, scope) == 3
        assert not owner.core.completed(db, scope)
        assert owner.core.completed(db, recovered)


@pytest.mark.parametrize(
    "on_time_weekly_recording", ["RETRYABLE_DATABASE_ERROR", "USAGE_NEEDS_REVIEW"], indirect=True
)
def test_actual_retry_or_blocked_context_keeps_later_normal_attempts(
    verified_week, monkeypatch, on_time_weekly_recording
):
    schedules, _, _, _, capsules = closed_budget_capsules(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    owner = EnqueuedLogRetention(
        schedules.sessions,
        tuple(capsules.traces.plans.values()),
        layout_method=stable_config(on_time_weekly_recording).method,
        enabled=True,
        clock=schedules.clock,
    )
    assert owner.discover() == 1
    key = next(iter(owner.pending))
    plan, scope, _ = owner.pending[key]
    with schedules.sessions() as db:
        exceptional = set(
            db.scalars(
                select(DomainEvent.aggregate_id).where(
                    DomainEvent.event_type.in_(owner.policy.exception_types)
                )
            )
        )
        assert exceptional
        original = set(
            db.scalars(
                select(DomainEvent.event_id).where(
                    DomainEvent.aggregate_id.in_(exceptional),
                    DomainEvent.event_type.in_(owner.policy.types),
                )
            )
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(DomainEvent)
                .where(DomainEvent.event_type == PRIMARY, DomainEvent.aggregate_id.in_(exceptional))
            )
            > 0
        )
    candidates = owner.candidates(scope, plan)
    assert not any(c.reference.layout_key in exceptional for c in candidates)
    for _ in range(16):
        result = owner.run_once()
        assert result["state"] in ("ready", "completed"), result
        if result["state"] == "completed":
            break
    with schedules.sessions() as db:
        assert original <= set(db.scalars(select(DomainEvent.event_id)))


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL", "").startswith("postgresql"),
    reason="native Outbox/32-pair slow-RTT contract",
)
def test_native_real_publisher_race_then_32_pair_original_transaction_budget(
    verified_week, monkeypatch, on_time_weekly_recording, record_property
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from aris.core.relay.models import EventPublication
    from aris.core.relay.schemas import ConsumerDefinition
    from aris.core.relay.service import DatabaseEventConsumer, EventRelay
    from tests.test_event_relay import LIMITS

    schedules, _, _, clock, capsules, owner, key, scope, candidates, approved = prepared(
        verified_week, monkeypatch, on_time_weekly_recording
    )
    from tests.progress_log_gate_checks import source_gate_yields_without_spending_failures

    source_gate_yields_without_spending_failures(owner, key, clock, monkeypatch)
    assert capsules.discover() == 1
    for _ in range(64):
        outcome = capsules.run_once()
        assert outcome["state"] in ("ready", "waiting", "completed"), outcome
        if outcome["state"] in ("waiting", "completed"):
            break
    with schedules.sessions.begin() as db:
        after_headers = owner.reader.disposed_layouts_in_transaction(
            db,
            owner.proofs[key],
            tuple({c.reference.layout_key: c.reference for c in candidates}.values()),
        )
    assert after_headers == approved
    chosen = min(
        (c for c in candidates if c.reference.layout_key in approved),
        key=lambda c: (c.group.primary.event.recorded_at, str(c.group.primary.event.event_id)),
    )

    class Unexpected(DatabaseEventConsumer):
        definition = ConsumerDefinition(
            consumer_id="fixture.enqueued",
            revision="1",
            events=(EventSelector(event_type=PRIMARY, event_version=1),),
        )

        def consume(self, session, envelope):
            raise AssertionError("Publication only")

    relay = EventRelay(
        schedules.sessions, [Unexpected()], LIMITS.model_copy(update={"batch_size": 1})
    )
    for _ in range(256):
        with schedules.sessions() as db:
            first = db.scalar(
                select(DomainEvent.event_id)
                .join(OutboxEntry, OutboxEntry.event_id == DomainEvent.event_id)
                .where(DomainEvent.event_type == PRIMARY, OutboxEntry.published_at.is_(None))
                .order_by(OutboxEntry.created_at, DomainEvent.event_id)
                .limit(1)
            )
        if first == str(chosen.group.primary.event.event_id):
            break
        assert first is not None
        assert relay.publish_once().published == 1
    else:
        pytest.fail("Cannot reach the actual original publication race target")
    gate = Barrier(2)

    def cleanup():
        gate.wait(timeout=5)
        try:
            with schedules.sessions.begin() as db:
                assert chosen.reference.layout_key in owner.reader.disposed_layouts_in_transaction(
                    db, owner.proofs[key], (chosen.reference,)
                )
                return owner.core.expire(db, scope, (chosen.group,))
        except DomainError as error:
            assert error.code == "CONFLICT"
            return None

    def publish():
        gate.wait(timeout=5)
        return relay.publish_once()

    with ThreadPoolExecutor(max_workers=2) as pool:
        clean, publisher = pool.submit(cleanup), pool.submit(publish)
        removed = clean.result(timeout=20)
        publisher.result(timeout=20)
    with schedules.sessions() as db:
        original = db.get(DomainEvent, str(chosen.group.primary.event.event_id))
        publication = db.get(EventPublication, str(chosen.group.primary.event.event_id))
        assert (removed == 1 and original is None and publication is None) or (
            removed is None and original is not None and publication is not None
        )
    refreshed = owner.candidates(scope, owner.pending[key][0])
    with schedules.sessions() as db:
        originals = tuple(c.group for c in refreshed if c.reference.layout_key in approved)
        approved_groups = []
        for offset in range(0, len(originals), 32):
            page = originals[offset : offset + 32]
            batch = owner.core.removable_groups(db, page)
            if batch:
                approved_groups.extend(batch)
            else:
                # A publisher win legitimately pins its original. The current
                # owner is conservative for a mixed page; choose the separate
                # budget sample through the same public checks one by one.
                for group in page:
                    approved_groups.extend(owner.core.removable_groups(db, (group,)))
            if len(approved_groups) >= 32:
                break
        approved_groups = tuple(approved_groups[:32])
    by_id = {c.group.primary.event.event_id: c for c in refreshed}
    positive = tuple(by_id[g.primary.event.event_id] for g in approved_groups)
    assert len(positive) == 32, "Need32 real still-unpublished approved originals"
    owner.pending[key] = (
        owner.pending[key][0],
        scope,
        positive + tuple(c for c in refreshed if c not in positive),
    )
    engine = schedules.sessions.kw["bind"]
    sql = []
    commits = []
    delay = float(os.environ.get("ARIS_ENQUEUED_TEST_SQL_DELAY", "0.1"))
    assert 0 <= delay <= 0.1

    def observe(conn, cursor, statement, *unused):
        sql.append(statement.split(None, 1)[0].upper())
        if delay:
            sleep(delay)

    def commit(conn):
        commits.append(True)
        if delay:
            sleep(delay)

    event.listen(engine, "before_cursor_execute", observe)
    event.listen(engine, "commit", commit)
    began = monotonic()
    try:
        outcome = owner.run_once()
    finally:
        elapsed = monotonic() - began
        event.remove(engine, "before_cursor_execute", observe)
        event.remove(engine, "commit", commit)
    record_property("actual_32_groups", outcome.get("groups", 0))
    record_property("batch_sql", len(sql))
    record_property("batch_commits", len(commits))
    record_property("batch_seconds", elapsed)
    record_property("per_sql_delay", delay)
    assert outcome["state"] in ("ready", "completed") and outcome["groups"] == 32, outcome
    assert len(commits) == 1 and len(sql) <= 80
    if delay:
        assert elapsed < 9.5, "Do not enlarge the original10s transaction budget"
