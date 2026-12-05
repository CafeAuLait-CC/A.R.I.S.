"""Saved absence episodes share the original sampling transaction and survive raw expiry."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from time import monotonic

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, event, inspect, select, text
from sqlalchemy.exc import DBAPIError

from aris.apps.ops.reporting_gap_history import GapHistoryWorkerConfig
from aris.core.access.models import RolePermission
from aris.core.contracts import DomainError
from aris.modules.lyra.gpu_presence_models import GpuPresenceIncidentRow
from aris.modules.lyra.gpu_presence_repo import GpuPresenceRepository
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.sampling_history_repo import SamplingHistoryRepository
from aris.modules.lyra.sampling_history_service import SamplingHistoryService
from aris.modules.vega.gpu_hardware_service import VegaGpuHardwareObservations
from aris.modules.vega.models import AgentMessage
from tests.test_activity_preview_service import SOURCE, preview_source
from tests.test_activity_preview_ui import HEADERS, interface
from tests.test_administration import admin_state
from tests.test_hardware_preview import BASE
from tests.test_mapping_history import history_state
from tests.test_recorded_usage import readings
from tests.test_resource_telemetry import put, resource_batch
from tests.test_usage_derivations import derivations
from tests.test_usage_ledger import ledger

__all__ = ["preview_source", "admin_state", "history_state", "derivations", "ledger", "readings"]


def prepared(state, two=False):
    _, archive, actor, readings = state
    service = SamplingHistoryService(
        archive, VegaGpuHardwareObservations(archive.sessions), presence_enabled=True
    )
    client = readings[0][4]
    for seq in range(8, 14):
        raw = resource_batch(seq=seq, observed_at=BASE + timedelta(hours=2, seconds=(seq - 8) * 15))
        if two:
            raw["resources"]["gpu"]["gpus"].append(
                {
                    **raw["resources"]["gpu"]["gpus"][0],
                    "gpu_uuid": "GPU-presence-second",
                    "index": 1,
                }
            )
        if seq in {9, 10}:
            raw["resources"]["gpu"]["gpus"] = []
            raw["resources"]["compute"].update(reported_processes=0, gpus=[])
        assert put(client, raw).status_code == 200
    return archive, actor, service


def test_presence_source_transaction_is_atomic_resumable_and_protects_unscanned_packets(
    preview_source,
    monkeypatch,
):
    archive, actor, service = prepared(preview_source)
    first = service.scan_next(actor, SOURCE, first_seq=8, max_messages=2)
    assert first.through_seq == 9 and first.presence_incidents_changed == 0
    with archive.sessions() as db:
        before = SamplingHistoryRepository(db).position(SOURCE)
        required = recording_source_requirements_in_transaction(
            db, SOURCE, deadline=monotonic() + 5
        )
        assert required.earliest_required_seq == 10

    def fail(mapper, connection, row):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Synthetic presence save failure", 503)

    event.listen(GpuPresenceIncidentRow, "before_insert", fail)
    try:
        with pytest.raises(DomainError):
            service.scan_next(actor, SOURCE, first_seq=8, max_messages=1)
    finally:
        event.remove(GpuPresenceIncidentRow, "before_insert", fail)
    with archive.sessions() as db:
        assert SamplingHistoryRepository(db).position(SOURCE) == before
        assert not tuple(db.scalars(select(GpuPresenceIncidentRow)))
    result = service.scan_next(actor, SOURCE, first_seq=8, max_messages=1)
    assert result.through_seq == 10 and result.presence_incidents_changed == 1
    opened = service.presence_latest(actor, SOURCE).records[0]
    assert opened.outcome == "ongoing" and opened.independent_missing == 1
    with monkeypatch.context() as patch:
        patch.setattr(GpuPresenceRepository, "get_many", lambda *args: {})
        with archive.sessions() as db, pytest.raises(DomainError) as missing:
            recording_source_requirements_in_transaction(db, SOURCE, deadline=monotonic() + 5)
        assert missing.value.status == 503
    final = service.scan_next(actor, SOURCE, first_seq=8, max_messages=128)
    assert final.state == "caught_up" and final.through_seq == 13
    saved = service.presence_latest(actor, SOURCE)
    assert len(saved.records) == 1 and saved.records[0].outcome == "recovered"
    assert (
        saved.records[0].independent_missing == 2 and saved.records[0].recovery.source_seq == "11"
    )
    assert not service.latest(actor, SOURCE)
    assert not service.scan_next(actor, SOURCE, first_seq=8).presence_incidents_changed
    caller = preview_source[3][0][4]
    for seq in range(14, 19):
        raw = resource_batch(
            seq=seq,
            observed_at=BASE + timedelta(hours=2, seconds=(seq - 8) * 15),
            gpu_quality="error" if seq == 15 else "ok",
        )
        if seq == 14:
            raw["resources"]["gpu"]["gpus"] = []
            raw["resources"]["compute"].update(reported_processes=0, gpus=[])
        assert put(caller, raw).status_code == 200
    service.scan_next(actor, SOURCE, first_seq=8)
    saved = service.presence_latest(actor, SOURCE)
    assert len(saved.records) == 2 and saved.records[0].outcome == "observation_gap"
    assert (
        saved.records[0].observation_lost.source_seq == "15" and saved.records[0].recovery is None
    )
    assert len(service.latest(actor, SOURCE)) == 1  # The component error has its own history.
    with pytest.raises(DomainError) as wrong_mode:
        SamplingHistoryService(archive, VegaGpuHardwareObservations(archive.sessions)).scan_next(
            actor, SOURCE, first_seq=8
        )
    assert wrong_mode.value.status == 409
    with archive.sessions.begin() as db:
        db.execute(
            delete(AgentMessage).where(
                AgentMessage.agent_id == SOURCE.agent_id, AgentMessage.seq >= 8
            )
        )
    assert service.presence_latest(actor, SOURCE) == saved
    with archive.sessions.begin() as db, pytest.raises(DBAPIError):
        db.execute(text("DELETE FROM gpu_presence_incidents"))
    with archive.sessions.begin() as db, pytest.raises(DBAPIError):
        db.execute(text("UPDATE gpu_presence_incidents SET canonical_record=canonical_record"))
    if archive.sessions.kw["bind"].dialect.name == "postgresql":
        with pytest.raises(DBAPIError), archive.sessions.begin() as db:
            db.execute(text("TRUNCATE gpu_presence_incidents"))
    with archive.sessions() as db:
        foreign_keys = inspect(db.get_bind()).get_foreign_keys("gpu_presence_incidents")
        assert any(
            key["constrained_columns"] == ["node_id", "agent_id"]
            and key["referred_table"] == "gpu_sampling_scan_progress"
            for key in foreign_keys
        )
    with pytest.raises(RuntimeError, match="forward repair"):
        command.downgrade(Config("alembic.ini"), "0089")


def test_presence_portal_paginates_simultaneous_cards_without_raw_reads_and_rechecks_node_access(
    preview_source, settings, monkeypatch
):
    archive, actor, service = prepared(preview_source, two=True)
    service.scan_next(actor, SOURCE, first_seq=8)
    app, surface, _, _ = interface(preview_source, settings)
    engine = archive.sessions.kw["bind"]

    def only_history(connection, cursor, statement, *args):
        assert statement.split(None, 1)[0].upper() in {"SELECT", "SET", "SHOW", "BEGIN"}
        assert (
            "agent_messages" not in statement.lower()
            and "usage_ledger_entries" not in statement.lower()
        )

    query = dict(view="gpu_presence_history", node_id="node-a", limit=1)
    with TestClient(app) as client:
        assert client.post("/internal/usage/activity/query", json=query).status_code == 401
        event.listen(engine, "before_cursor_execute", only_history)
        try:
            response = client.post("/internal/usage/activity/query", headers=HEADERS, json=query)
            assert response.status_code == 200, response.text
            page = response.json()
            assert (
                page["tracking_started"]
                and len(page["items"]) == 1
                and page["next_before_seq"] == "9"
            )
            again = client.post(
                "/internal/usage/activity/query",
                headers=HEADERS,
                json={
                    **query,
                    "before_seq": page["next_before_seq"],
                    "before_gpu_uuid": page["next_before_gpu_uuid"],
                },
            ).json()
            assert (
                len(again["items"]) == 1
                and again["items"][0]["gpu_uuid"] != page["items"][0]["gpu_uuid"]
            )
            assert again["next_before_seq"] is None and again["next_before_gpu_uuid"] is None
            assert all(
                field not in response.text
                for field in ("fingerprint", "username", "owner_id", "agent_id")
            )
        finally:
            event.remove(engine, "before_cursor_execute", only_history)
        for fields in (
            {"before_seq": "9"},
            {"before_gpu_uuid": "GPU-only"},
            {"limit": True},
            {"limit": 33},
            {"owner_id": "other"},
        ):
            assert (
                client.post(
                    "/internal/usage/activity/query", headers=HEADERS, json={**query, **fields}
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
        original = GpuPresenceRepository.latest

        def revoke_after_read(reader, *args, **kwargs):
            result = original(reader, *args, **kwargs)
            with archive.sessions.begin() as db:
                db.execute(delete(RolePermission))
            return result

        with monkeypatch.context() as patch:
            patch.setattr(GpuPresenceRepository, "latest", revoke_after_read)
            assert (
                client.post(
                    "/internal/usage/activity/query", headers=HEADERS, json=query
                ).status_code
                == 403
            )


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"),
    reason="Native PostgreSQL sampling source locks required",
)
def test_native_presence_workers_share_one_cursor_and_no_duplicate_rows(preview_source):
    archive, actor, service = prepared(preview_source)
    barrier = Barrier(2)

    def run():
        barrier.wait(timeout=5)
        return service.scan_next(actor, SOURCE, first_seq=8)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert all(result.state == "caught_up" for result in results)
    assert len(service.presence_latest(actor, SOURCE).records) == 1


def test_empty_presence_migration_roundtrip_and_explicit_worker_configuration(
    database_url, monkeypatch
):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0089")
    command.upgrade(cfg, "0090")
    engine = create_engine(database_url)
    try:
        assert "gpu_presence_incidents" in inspect(engine).get_table_names()
        command.downgrade(cfg, "0089")
        assert "gpu_presence_incidents" not in inspect(engine).get_table_names()
        command.upgrade(cfg, "0090")
    finally:
        engine.dispose()
    from uuid import uuid4

    values = dict(
        database_url=database_url, actor_id=uuid4(), sources=({"source": SOURCE, "first_seq": 1},)
    )
    assert "track_gpu_presence" not in GapHistoryWorkerConfig(**values).model_dump_json()
    with pytest.raises(ValueError):
        GapHistoryWorkerConfig(**values, track_gpu_presence=True)
    assert GapHistoryWorkerConfig(
        **values, sampling_sources=values["sources"], track_gpu_presence=True
    ).track_gpu_presence


def test_forward_presence_migration_preserves_existing_sampling_progress_and_fault_history(
    preview_source, database_url, monkeypatch
):
    monkeypatch.setenv("ARIS_DATABASE_URL", database_url)
    _, archive, actor, readings = preview_source
    client = readings[0][4]
    for seq in range(8, 12):
        raw = resource_batch(
            seq=seq,
            observed_at=BASE + timedelta(hours=2, seconds=(seq - 8) * 15),
            gpu_quality="error" if seq < 10 else "ok",
        )
        assert put(client, raw).status_code == 200
    original = SamplingHistoryService(archive, VegaGpuHardwareObservations(archive.sessions))
    assert original.scan_next(actor, SOURCE, first_seq=8).through_seq == 11
    faults = original.latest(actor, SOURCE)
    assert faults and faults[0].outcome == "recovered"
    with archive.sessions() as db:
        before = SamplingHistoryRepository(db).position(SOURCE)
        assert before is not None and before.presence is None
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "0089")
    command.upgrade(cfg, "0090")
    with archive.sessions() as db:
        assert SamplingHistoryRepository(db).position(SOURCE) == before
    assert original.latest(actor, SOURCE) == faults
    started = SamplingHistoryService(
        archive, VegaGpuHardwareObservations(archive.sessions), presence_enabled=True
    )
    # Existing packets cannot fabricate a historic absence during first enable.
    assert started.scan_next(actor, SOURCE, first_seq=8).through_seq == 11
    assert not started.presence_latest(actor, SOURCE).records


def test_large_presence_position_keeps_all_cards_and_rejects_overflow_atomically(preview_source):
    _, archive, actor, readings = preview_source
    client = readings[0][4]

    def packet(seq, group):
        raw = resource_batch(seq=seq, observed_at=BASE + timedelta(hours=2, seconds=(seq - 8) * 15))
        prototype = raw["resources"]["gpu"]["gpus"][0]
        raw["resources"]["gpu"]["gpus"] = [
            {**prototype, "gpu_uuid": f"GPU-wide-{group}-{index}", "index": index}
            for index in range(64)
        ]
        raw["resources"]["compute"].update(reported_processes=0, gpus=[])
        return raw

    for seq in range(8, 12):
        assert put(client, packet(seq, "a" if seq == 8 else "b")).status_code == 200
    service = SamplingHistoryService(
        archive, VegaGpuHardwareObservations(archive.sessions), presence_enabled=True
    )
    assert service.scan_next(actor, SOURCE, first_seq=8).through_seq == 11
    with archive.sessions() as db:
        before = SamplingHistoryRepository(db).position(SOURCE)
        assert before is not None and len(before.presence.cards) == 128
        assert len(before.model_dump_json()) > 8192
        assert len(tuple(db.scalars(select(GpuPresenceIncidentRow)))) == 64
    assert len(service.presence_latest(actor, SOURCE, limit=33).records) == 33
    for seq in (12, 13):
        assert put(client, packet(seq, "c")).status_code == 200
    with pytest.raises(DomainError) as overflow:
        service.scan_next(actor, SOURCE, first_seq=8)
    assert overflow.value.status == 503
    with archive.sessions() as db:
        assert SamplingHistoryRepository(db).position(SOURCE) == before
        assert len(tuple(db.scalars(select(GpuPresenceIncidentRow)))) == 64
        needed = recording_source_requirements_in_transaction(db, SOURCE, deadline=monotonic() + 5)
        assert needed.earliest_required_seq == 12
