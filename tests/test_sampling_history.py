from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, text
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import RolePermission
from aris.core.contracts import DomainError
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.sampling_history import advance_sampling_history, initial_sampling_position
from aris.modules.lyra.sampling_history_models import SamplingIncidentRow
from aris.modules.lyra.sampling_history_repo import SamplingHistoryRepository
from aris.modules.lyra.sampling_history_service import SamplingHistoryService
from aris.modules.vega.gpu_hardware_service import VegaGpuHardwareObservations
from aris.modules.vega.models import AgentMessage
from tests.test_activity_preview_service import SOURCE, preview_source
from tests.test_activity_preview_ui import HEADERS, interface
from tests.test_administration import admin_state
from tests.test_hardware_preview import BASE, inputs
from tests.test_mapping_history import history_state
from tests.test_recorded_usage import readings
from tests.test_resource_telemetry import put, resource_batch
from tests.test_usage_derivations import derivations
from tests.test_usage_ledger import ledger

__all__ = ["preview_source", "admin_state", "history_state", "derivations", "ledger", "readings"]


def fold(specs, *, page=128, observations=None):
    if observations is None:
        _, _, batches = inputs(specs)
        observations = tuple(item for batch in batches for item in batch.observations)
    source = SOURCE.model_copy(
        update={
            "agent_id": observations[0].reference.agent_id,
            "node_id": observations[0].reference.node_id,
        }
    )
    position = initial_sampling_position(source, 1, 180)
    records = {}
    for offset in range(0, len(observations), page):
        selected = observations[offset : offset + page]
        position, changed = advance_sampling_history(
            position,
            tuple(item.reference for item in selected),
            selected,
            now=BASE + timedelta(hours=1),
        )
        records.update((item.first_error.source_seq, item) for item in changed)
    return position, tuple(records.values())


def test_sampling_history_stitches_pages_and_defers_same_time_conflicting_recovery():
    specs = [
        {},
        {"quality": "error"},
        {"quality": "error", "gpu_seconds": 15},
        {"quality": "error"},
        {},
        {},
    ]
    _, _, source_batches = inputs(specs)
    frames = tuple(item for batch in source_batches for item in batch.observations)
    whole = fold(specs, observations=frames)
    assert fold(specs, page=1, observations=frames) == whole
    position, (value,) = whole
    assert value.outcome == "recovered" and value.independent_errors == 2
    assert (
        value.first_error.source_seq == "2"
        and value.last_error.source_seq == "4"
        and value.recovery.source_seq == "5"
    )
    assert position.open_incident is None and position.pending_point.source_seq == "6"
    # Recovery isn't finalized until a different component time arrives. A conflicting
    # copy of the same time in another page invalidates that pending recovery.
    bad = [{"quality": "error"}, {}, {"gpu_seconds": 15, "utilization": 11}, {}]
    _, (uncertain,) = fold(bad, page=1)
    assert uncertain.outcome == "observation_gap" and uncertain.recovery is None
    _, records = fold([{}, {}, {}, {}], page=1)
    assert records == ()
    for bad_frame in (
        {"seconds": 400},
        {"quality": "unsupported"},
        {"gpu_seconds": 0},
        {"seconds": 30, "gpu_seconds": 15},
    ):
        specs = [
            {"quality": "error"},
            {"quality": "error"},
            bad_frame,
            {"seconds": 415},
            {"seconds": 430},
        ]
        _, values = fold(specs, page=1)
        assert values and all(item.outcome != "recovered" for item in values)


def test_sampling_scan_is_atomic_authorized_resumable_and_retention_protected(
    preview_source, monkeypatch
):
    _, archive, actor, readings = preview_source
    service = SamplingHistoryService(archive, VegaGpuHardwareObservations(archive.sessions))
    client = readings[0][4]
    # Add a fresh source range independent of the fixture's earlier ledger facts.
    start = BASE + timedelta(hours=2)
    for seq in range(8, 14):
        raw = resource_batch(
            seq=seq,
            observed_at=start + timedelta(seconds=(seq - 8) * 15),
            gpu_quality="error" if seq < 11 else "ok",
        )
        assert put(client, raw).status_code == 200
    first = service.scan_next(actor, SOURCE, first_seq=8, max_messages=2)
    assert first.state == "more" and first.through_seq == 9
    opened = service.latest(actor, SOURCE)[0]
    assert opened.outcome == "ongoing" and opened.independent_errors == 1
    with archive.sessions() as db:
        from time import monotonic

        required = recording_source_requirements_in_transaction(
            db, SOURCE, deadline=monotonic() + 5
        )
        assert required.earliest_required_seq == 10
    original = SamplingHistoryRepository.save
    with monkeypatch.context() as patch:

        def interrupted(*args):
            raise RuntimeError("fixture interrupted progress")

        patch.setattr(SamplingHistoryRepository, "save", interrupted)
        with pytest.raises(RuntimeError, match="fixture interrupted progress"):
            service.scan_next(actor, SOURCE, first_seq=8, max_messages=2)
    with archive.sessions() as db:
        assert SamplingHistoryRepository(db).position(SOURCE).through_seq == 9
    assert service.latest(actor, SOURCE) == (opened,)
    assert SamplingHistoryRepository.save is original
    second = service.scan_next(actor, SOURCE, first_seq=8, max_messages=2)
    assert second.through_seq == 11 and second.state == "more"
    result = service.scan_next(actor, SOURCE, first_seq=8)
    assert result.state == "caught_up" and result.through_seq == 13
    (recovered,) = service.latest(actor, SOURCE)
    assert recovered.outcome == "recovered" and recovered.independent_errors == 3
    assert recovered.recovery.source_seq == "11"
    assert service.scan_next(actor, SOURCE, first_seq=8).incidents_changed == 0
    with pytest.raises(DomainError) as binding:
        service.scan_next(actor, SOURCE, first_seq=9)
    assert binding.value.code == "CONFLICT"
    with archive.sessions.begin() as db:
        db.execute(delete(AgentMessage).where(AgentMessage.seq.between(8, 13)))
    assert service.latest(actor, SOURCE) == (recovered,)
    with archive.sessions.begin() as db:
        db.execute(delete(RolePermission))
    with pytest.raises(DomainError) as denied:
        service.latest(actor, SOURCE)
    assert denied.value.code == "PERMISSION_DENIED"


def test_sampling_history_missing_source_and_failed_commit_do_not_invent_progress(preview_source):
    _, archive, actor, readings = preview_source
    service = SamplingHistoryService(archive, VegaGpuHardwareObservations(archive.sessions))
    # The fixture has no seq 1/2. A scan persists the initial boundary and stops there.
    result = service.scan_next(actor, SOURCE, first_seq=1)
    assert result.state == "missing" and result.missing_seq == 1 and result.through_seq == 0
    assert service.latest(actor, SOURCE) == ()
    engine = archive.sessions.kw["bind"]

    def interrupted(_):
        raise RuntimeError("fixture before health commit")

    event.listen(engine, "commit", interrupted)
    try:
        with pytest.raises(RuntimeError, match="fixture before health commit"):
            service.scan_next(actor, SOURCE, first_seq=1)
    finally:
        event.remove(engine, "commit", interrupted)
    with archive.sessions() as db:
        assert SamplingHistoryRepository(db).position(SOURCE).through_seq == 0


def test_sampling_history_migration_refuses_erasing_facts_and_closed_changes(preview_source):
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "0057")
    command.upgrade(cfg, "head")
    command.check(cfg)
    _, archive, actor, _ = preview_source
    service = SamplingHistoryService(archive, VegaGpuHardwareObservations(archive.sessions))
    service.scan_next(actor, SOURCE, first_seq=3)
    with pytest.raises(RuntimeError, match="GPU sampling history prevents downgrade"):
        command.downgrade(cfg, "0057")
    # A closed incident remains immutable even for SQL callers.
    _, (closed,) = fold([{"quality": "error"}, {}, {}])
    from aris.modules.lyra.trace_consumer_schemas import canonical_trace

    with archive.sessions.begin() as db:
        db.add(
            SamplingIncidentRow(
                node_id=closed.source.node_id,
                agent_id=closed.source.agent_id,
                first_seq=int(closed.first_error.source_seq),
                canonical_record=canonical_trace(closed),
            )
        )
    with pytest.raises(DBAPIError):
        with archive.sessions.begin() as db:
            db.execute(text("UPDATE gpu_sampling_incidents SET canonical_record=canonical_record"))
    with pytest.raises(DBAPIError):
        with archive.sessions.begin() as db:
            db.execute(text("DELETE FROM gpu_sampling_incidents"))


def test_sampling_history_read_interface_pages_without_source_or_personal_data(
    preview_source, settings
):
    app, surface, _, _ = interface(preview_source, settings)
    _, records = fold([{"quality": "error"}, {}, {}, {"quality": "error"}, {}, {}])
    from aris.modules.lyra.trace_consumer_schemas import canonical_trace

    with surface.history.sessions.begin() as db:
        for value in records:
            db.add(
                SamplingIncidentRow(
                    node_id=value.source.node_id,
                    agent_id=value.source.agent_id,
                    first_seq=int(value.first_error.source_seq),
                    canonical_record=canonical_trace(value),
                )
            )
    engine = surface.history.sessions.kw["bind"]

    def saved_reads_only(conn, cursor, statement, *args):
        assert statement.split(None, 1)[0].upper() in {"SELECT", "SET", "SHOW", "BEGIN"}
        assert (
            "agent_messages" not in statement.lower()
            and "usage_ledger_entries" not in statement.lower()
        )

    query = {"view": "gpu_sampling_history", "node_id": "node-a", "limit": 1}
    with TestClient(app) as client:
        assert client.post("/internal/usage/activity/query", json=query).status_code == 401
        event.listen(engine, "before_cursor_execute", saved_reads_only)
        try:
            response = client.post("/internal/usage/activity/query", headers=HEADERS, json=query)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            page = response.json()
            assert len(page["items"]) == 1 and page["next_before_seq"] == "4"
            assert page["items"][0]["outcome"] == "recovered"
            second = client.post(
                "/internal/usage/activity/query",
                headers=HEADERS,
                json={**query, "before_seq": page["next_before_seq"]},
            ).json()
            assert len(second["items"]) == 1 and second["next_before_seq"] is None
            assert "source_fingerprint" not in response.text and "username" not in response.text
        finally:
            event.remove(engine, "before_cursor_execute", saved_reads_only)
        for change in ({"limit": 33}, {"limit": True}, {"owner_id": "other"}, {"before_seq": "0"}):
            assert (
                client.post(
                    "/internal/usage/activity/query", headers=HEADERS, json={**query, **change}
                ).status_code
                == 422
            )
        assert (
            client.post(
                "/internal/usage/activity/query",
                headers=HEADERS,
                json={**query, "node_id": "other"},
            ).status_code
            == 403
        )
        with surface.history.sessions.begin() as db:
            db.execute(delete(RolePermission))
        assert (
            client.post("/internal/usage/activity/query", headers=HEADERS, json=query).status_code
            == 403
        )


def test_postgres_sampling_workers_serialize_the_same_source_without_duplicate_incidents(
    preview_source,
):
    _, archive, actor, readings = preview_source
    if archive.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL advisory lock concurrency")
    client = readings[0][4]
    for seq in range(8, 14):
        assert (
            put(
                client,
                resource_batch(
                    seq=seq,
                    observed_at=BASE + timedelta(hours=2, seconds=(seq - 8) * 15),
                    gpu_quality="error" if seq < 11 else "ok",
                ),
            ).status_code
            == 200
        )
    barrier = Barrier(2)

    def run():
        scanner = SamplingHistoryService(archive, VegaGpuHardwareObservations(archive.sessions))
        barrier.wait(timeout=5)
        return scanner.scan_next(actor, SOURCE, first_seq=8, max_messages=2)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = tuple(pool.map(lambda _: run(), range(2)))
    assert {first.through_seq, second.through_seq} == {9, 11}
    scanner = SamplingHistoryService(archive, VegaGpuHardwareObservations(archive.sessions))
    assert scanner.scan_next(actor, SOURCE, first_seq=8).through_seq == 13
    (incident,) = scanner.latest(actor, SOURCE)
    assert incident.independent_errors == 3 and incident.outcome == "recovered"


def test_sampling_worker_isolates_one_node_failure_and_keeps_existing_report_scans(
    monkeypatch, capsys
):
    import signal
    from types import SimpleNamespace
    from uuid import UUID

    from aris.apps.ops.reporting_gap_history import GapHistoryWorkerConfig, _run_scans
    from aris.core.commands.schemas import ActorContext

    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda name, handler: handlers.update({name: handler}))
    other = SOURCE.model_copy(update={"node_id": "node-b", "agent_id": "agent-b"})
    bindings = [
        {"source": item.model_dump(mode="json"), "first_seq": 1} for item in (SOURCE, other)
    ]
    config = GapHistoryWorkerConfig(
        enabled=True,
        database_url="sqlite+pysqlite:///unused.sqlite",
        actor_id=UUID("6a57b186-efbf-4a5e-940a-737fea84ac34"),
        sources=bindings,
        sampling_sources=bindings,
    )
    reports = []
    samples = []

    class Reports:
        def scan_next(self, actor, source, **kwargs):
            reports.append(source.node_id)
            return SimpleNamespace(
                state="caught_up",
                missing_seq=None,
                saved=0,
                received_silence=False,
                model_dump_json=lambda: "{}",
            )

    class Samples:
        def scan_next(self, actor, source, **kwargs):
            samples.append(source.node_id)
            if source.node_id == "node-a":
                raise DomainError("DEPENDENCY_UNAVAILABLE", "fixture", 503)
            handlers[signal.SIGTERM](None, None)
            return SimpleNamespace(
                state="caught_up",
                missing_seq=None,
                incidents_changed=1,
                model_dump=lambda **kwargs: {"node_id": source.node_id, "state": "caught_up"},
            )

    _run_scans(
        Reports(),
        ActorContext(actor_id=config.actor_id, request_id="worker-fixture"),
        config,
        128,
        Samples(),
    )
    assert reports == samples == ["node-a", "node-b"]
    assert '"error_code": "DEPENDENCY_UNAVAILABLE"' in capsys.readouterr().out
