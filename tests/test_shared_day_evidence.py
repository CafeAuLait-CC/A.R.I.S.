"""Read the actual archived packets behind a saved exclusive-method day in an isolated DB."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.audit import AuditEntry
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.coverage_service import ProcessingCoverageService
from aris.modules.lyra.ledger_schemas import UsagePostingConfiguration
from aris.modules.lyra.models import SharedDaySealedCellRow, SharedDaySealRow
from aris.modules.lyra.residency_sessions import residency_fingerprint
from aris.modules.lyra.saved_day_sources import SavedDaySourcesService
from aris.modules.lyra.shared_day_evidence import SharedDayEvidence, SharedDayEvidenceRequest
from aris.modules.lyra.shared_day_seal import SharedDaySealRequest, SharedDaySealService
from aris.modules.lyra.shared_day_source_ranges import locate_day_source_ranges
from aris.modules.lyra.trace_attestation_service import TraceAttestationService
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeRequest
from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService
from aris.modules.lyra.weekly_from_daily import WeeklySourceDay
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.lyra.window_snapshot_schemas import CaptureUsageWindow, WindowManifestSelection
from aris.modules.lyra.window_snapshot_service import UsageWindowSnapshotService
from aris.modules.vega.models import AgentMessage, Node
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from aris.modules.vega.usage_service import VegaUsageObservations
from tests.test_administration import NOW, admin_state
from tests.test_heartbeat import beat, heartbeat
from tests.test_historical_usage_facts import owner, ownership
from tests.test_mapping_history import assign, history_state
from tests.test_processing_coverage import attest, capture_request, head
from tests.test_resource_telemetry import put, resource_batch
from tests.test_trace_consumer import CONTEXT, configuration

__all__ = ["admin_state", "history_state"]


def capture_archived_shared_day(history_state, client, second_member):
    _, sessions, _, actor, _, clock, identities = history_state
    assign(history_state, 0, user=0, username="linux-a")
    if second_member is not None:
        assign(history_state, 0, user=second_member, username="linux-b")
    with sessions.begin() as db:
        db.get(Node, "node-a").agent_id = "agent-a"
        role = Role(id=str(uuid4()), name="history-reviewer")
        db.add(role)
        db.flush()
        for name in ("usage.read_all", "usage.correct_reports"):
            permission = Permission(id=str(uuid4()), name=name)
            db.add(permission)
            db.flush()
            db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                role_id=role.id,
                user_id=str(actor),
                scope_type="node",
                scope_id="node-a",
            )
        )

    for i, seconds in enumerate((0, 15, 15, 30, 45, 60, 75)):
        batch = resource_batch(seq=3 + i, observed_at=NOW + timedelta(seconds=seconds))
        people = [owner(1001, "linux-a"), owner(1002, "linux-b")] if 0 < seconds < 75 else []
        batch["resources"]["compute"].update(
            reported_processes=len(people),
            gpus=[{"gpu_uuid": "GPU-a", "reported_processes": len(people)}] if people else [],
        )
        ownership(batch, people)
        assert put(client, batch).status_code == 200

    assert (
        beat(
            client, heartbeat(seq=10, observed_at=(NOW + timedelta(seconds=76)).isoformat())
        ).status_code
        == 200
    )
    captured_at = max(datetime.now(UTC), NOW + timedelta(days=8))
    clock["now"] = captured_at

    def now():
        return captured_at

    cfg = configuration(initial_after_seq=2)
    archive = VegaUsageArchive(sessions, clock=now)
    trace = UsageTraceConsumerService(
        sessions, archive, VegaUsageObservations(sessions), configuration=cfg, clock=now
    )
    receipt = trace.consume(
        CONTEXT,
        UsageTraceConsumeRequest(
            id=uuid4(),
            expected_configuration_fingerprint=cfg.fingerprint,
            expected_revision=0,
            through_seq=10,
        ),
    )
    proofs = TraceAttestationService(sessions, trace, clock=now)
    proof = attest(proofs, trace, trace.exact(receipt.id))
    config = ProcessingCoverageConfiguration(
        method="indexed_sampled_residency_edges",
        trace=cfg,
        recording=UsagePostingConfiguration(
            source_ref="shared-test",
            recording_start_at=NOW,
            timing_fingerprint=residency_fingerprint(cfg.continuity, cfg.formation),
        ),
        gpu_uuids=("GPU-a",),
    )
    service = ProcessingCoverageService(
        sessions, proofs, archive, identities, configuration=config, clock=now
    )
    start = NOW.replace(hour=0)
    end = start + timedelta(days=1)
    manifest = service.record(
        CONTEXT, capture_request(service, proof, NOW, NOW + timedelta(seconds=75))
    ).manifest
    windows = UsageWindowSnapshotService(
        sessions, service, archive, identities, configuration=config, clock=now
    )
    with sessions() as db:
        ceiling = archive.head_in_transaction(
            db, UsageArchiveHeadQuery(agent_id="agent-a", node_id="node-a")
        )
    saved = windows.capture(
        CONTEXT,
        CaptureUsageWindow(
            id=uuid4(),
            query=UsageWindowQuery(node_id="node-a", start_at=start, end_at=end),
            expected_configuration_fingerprint=config.fingerprint,
            expected_source_fingerprint=ceiling.fingerprint,
            ledger=head(service),
            manifests=(
                WindowManifestSelection(
                    id=manifest.analysis.request.id, fingerprint=manifest.fingerprint
                ),
            ),
        ),
    ).snapshot

    return windows, saved, archive, now


@pytest.mark.parametrize(
    "second_member", [1, 0, None], ids=["separate_members", "same_member", "unresolved_member"]
)
def test_exact_shared_day_sources_preserve_personal_time_after_packet_retirement(
    history_state, client, second_member
):
    _, sessions, _, actor, users, _, _ = history_state
    _, saved, archive, now = capture_archived_shared_day(history_state, client, second_member)
    config = saved.window.configuration
    start = saved.window.query.start_at
    request = SharedDayEvidenceRequest(
        node_id="node-a",
        snapshot_id=saved.request.id,
        expected_snapshot_fingerprint=saved.fingerprint,
        first_seq=3,
        last_seq=9,
    )
    reader = SavedDaySourcesService(sessions, clock=now)

    def read(user, value):
        with sessions() as db:
            return reader.shared_evidence_in_transaction(
                db, ActorContext(actor_id=user, request_id="old-source-review"), value
            )

    personal = UUID(users[0])
    with pytest.raises(DomainError) as denied:
        read(personal, request)
    assert denied.value.code == "PERMISSION_DENIED"
    for changes in (
        {"node_id": "other-node"},
        {"snapshot_id": uuid4()},
        {"expected_snapshot_fingerprint": "f" * 64},
        {"first_seq": 4},
    ):
        with pytest.raises(DomainError):
            read(actor, request.model_copy(update=changes))
    original = WeeklySourceDay(
        day=start.date(),
        snapshot_id=request.snapshot_id,
        snapshot_fingerprint=request.expected_snapshot_fingerprint,
        rollup_fingerprint="a" * 64,
        coverage=saved.window.coverage,
    )

    def locate(db):
        return locate_day_source_ranges(
            db, archive, original, config, saved.window.query.timezone, now()
        )

    with sessions() as db:
        (located,) = locate(db)
        assert located.request == request
        assert (located.start_at, located.end_at, located.cell_count) == (
            NOW + timedelta(seconds=15),
            NOW + timedelta(seconds=60),
            1,
        )
        # Sequence continuity is checked for the whole chosen range, not just both ends.
        db.execute(delete(AgentMessage).where(AgentMessage.seq == 6))
        with pytest.raises(DomainError, match="incomplete"):
            locate(db)
        db.rollback()
    result = read(actor, request)
    (interval,) = result.intervals
    assert interval.all_owners_confirmed is (second_member is not None)
    expected = {personal, UUID(users[1])} if second_member == 1 else {personal}
    assert set(interval.confirmed_members) == expected
    assert interval.end_at - interval.start_at == timedelta(seconds=45)
    assert result == read(actor, request)
    encoded = result.model_dump_json()
    assert "linux-a" not in encoded and "linux-b" not in encoded
    seals = SharedDaySealService(sessions, clock=now)
    reviewer = ActorContext(actor_id=actor, request_id="seal-reviewed-day")
    member = ActorContext(actor_id=personal, request_id="own-usage")
    spec = SharedDaySealRequest(source=request, expected_evidence_fingerprint=result.fingerprint)
    wrong = spec.model_copy(update={"expected_evidence_fingerprint": "f" * 64})
    with pytest.raises(DomainError) as unauthorized:
        seals.seal(member, spec)
    assert unauthorized.value.code == "PERMISSION_DENIED"
    with pytest.raises(DomainError) as changed:
        seals.seal(reviewer, wrong)
    assert changed.value.code == "CONFLICT"
    if sessions.kw["bind"].dialect.name == "postgresql" and second_member == 1:
        gate = Barrier(2)

        def concurrent_seal(_):
            gate.wait(timeout=10)
            return seals.seal(reviewer, spec)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_seal, second_seal = pool.map(concurrent_seal, range(2))
        assert first_seal == second_seal
    else:
        first_seal = seals.seal(reviewer, spec)
    assert first_seal.evidence == result
    assert first_seal == seals.seal(reviewer, spec)
    expanded = request.model_copy(update={"last_seq": 10})
    second_range = read(actor, expanded)
    assert second_range.fingerprint != result.fingerprint
    with pytest.raises(DomainError) as overlap:
        seals.seal(
            reviewer,
            SharedDaySealRequest(
                source=expanded, expected_evidence_fingerprint=second_range.fingerprint
            ),
        )
    assert overlap.value.code == "CONFLICT"
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(SharedDaySealRow)) == 1
        assert db.scalar(select(func.count()).select_from(SharedDaySealedCellRow)) == 1
        assert (
            db.scalar(
                select(func.count())
                .select_from(AuditEntry)
                .where(AuditEntry.action == "lyra.shared_day_evidence.sealed")
            )
            == 1
        )
    for operation in (
        update(SharedDaySealRow).values(canonical_evidence="{}"),
        delete(SharedDaySealedCellRow),
    ):
        with pytest.raises(DBAPIError), sessions.begin() as db:
            db.execute(operation)
    with sessions.begin() as db:
        db.execute(delete(AgentMessage).where(AgentMessage.seq == 5))
    with pytest.raises(DomainError) as missing:
        read(actor, request)
    assert missing.value.code == "DEPENDENCY_UNAVAILABLE"
    assert seals.seal(reviewer, spec) == first_seal
    with sessions() as db:
        assert locate(db) == ()
        assert seals.read_in_transaction(db, reviewer, spec) == first_seal
        with pytest.raises(DomainError) as unauthorized_read:
            seals.read_in_transaction(db, member, spec)
        assert unauthorized_read.value.code == "PERMISSION_DENIED"
    if second_member == 1:
        with pytest.raises(
            RuntimeError, match="historical shared residency evidence prevents downgrade"
        ):
            command.downgrade(Config("alembic.ini"), "0095")
    assert SharedDayEvidence.model_validate_json(encoded) == result
    with pytest.raises(ValueError, match="differs from its captured intervals"):
        SharedDayEvidence.model_validate(
            {**result.model_dump(), "identity_revision": result.identity_revision + 1}
        )

    # A new digest over duplicated intervals is internally consistent but must
    # never turn one physical span into two billable spans.
    def rehash(cells, segments):
        modified = result.model_copy(update={"original_cells": cells, "intervals": segments})
        return SharedDayEvidence.model_validate_json(
            modified.model_copy(
                update={"fingerprint": modified.content_fingerprint()}
            ).model_dump_json()
        )

    (original,) = result.original_cells
    middle = interval.start_at + timedelta(seconds=15)
    first = original.model_copy(update={"end_at": middle})
    second = original.model_copy(update={"start_at": middle})
    left = interval.model_copy(update={"end_at": middle})
    right = interval.model_copy(update={"start_at": middle})
    assert rehash((first, second), (left, right)).intervals == (left, right)
    other = original.model_copy(update={"gpu_uuid": "GPU-z"})
    other_segment = interval.model_copy(update={"gpu_uuid": "GPU-z"})
    assert len(rehash((original, other), (interval, other_segment)).intervals) == 2
    for cells, segments in (
        ((original, original), (interval, interval)),
        ((second, first), (right, left)),
        ((original, second), (interval, right)),
        ((other, original), (other_segment, interval)),
    ):
        with pytest.raises(ValueError, match="ordered and disjoint"):
            rehash(cells, segments)
    duplicate = interval.model_copy(update={"confirmed_members": (personal, personal)})
    with pytest.raises(ValueError, match="unique members"):
        rehash((original,), (duplicate,))
