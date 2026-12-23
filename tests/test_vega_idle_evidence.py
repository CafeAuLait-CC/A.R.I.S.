"""Continuous GPU idle evidence from real ingestion, including out-of-order delivery."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError

from aris.core.db import build_engine, session_factory
from aris.modules.vega.idle_evidence import VegaIdleEvidence
from aris.modules.vega.models import GpuDevice, Node
from aris.modules.vega.resource_schemas import ResourceTelemetryBatch
from aris.modules.vega.schemas import Heartbeat
from aris.modules.vega.service import VegaService
from tests.resource_fixtures import samples
from tests.test_heartbeat import heartbeat
from tests.test_resource_telemetry import resource_batch


def at(seconds):
    return datetime(2026, 12, 22, tzinfo=UTC) + timedelta(seconds=seconds)


@pytest.fixture
def archive(settings, monkeypatch):
    engine = build_engine(settings.database_url)
    sessions = session_factory(engine)
    source = VegaService(sessions, settings)
    clock = [at(0)]
    monkeypatch.setattr(
        "aris.modules.vega.service.datetime", type("Time", (), {"now": lambda tz: clock[0]})
    )

    def tick(
        seq,
        t,
        *,
        busy=False,
        util=0,
        memory=0,
        age=0,
        unknown=False,
        missing=False,
        skip=False,
        error=False,
        delay=2,
        replay=False,
    ):
        sample = samples()[0]
        gpus = [
            sample.model_copy(update={"utilization_percent": util, "memory_used_mib": memory}),
            sample.model_copy(update={"gpu_uuid": "GPU-b", "index": 1}),
        ]
        payload = resource_batch(seq, gpus=gpus, observed_at=at(t), compute_age=age)
        payload["sent_at"] = at(t)
        compute = payload["resources"]["compute"]
        # GPU-b is always occupied, even if the driver reports 0% utilization.
        compute["reported_processes"] = 1 + int(busy)
        compute["gpus"] = [{"gpu_uuid": "GPU-b", "reported_processes": 1}]
        if not missing:
            compute["gpus"].append({"gpu_uuid": "GPU-a", "reported_processes": int(busy)})
        if unknown:
            compute.update(quality="unknown", gpus=[], reported_processes=None)
        # The collector delivers the last heartbeat BEFORE the telemetry.
        clock[0] = at(t + delay - 1)
        if not skip:
            source.ingest(
                Heartbeat.model_validate(
                    heartbeat(
                        seq + 1,
                        observed_at=at(t + 0.1),
                        sent_at=at(t + 0.1),
                        collector_status="error" if error else "ok",
                    )
                ),
                "fixture",
            )
        clock[0] = at(t + delay)
        if not replay:
            source.ingest(ResourceTelemetryBatch.model_validate(payload), "fixture")

    try:
        yield sessions, tick
    finally:
        engine.dispose()


def read(db, *, t=33, since=0, gpu="GPU-a", lock=False):
    return VegaIdleEvidence(60).read_in_transaction(
        db, node_id="node-a", gpu_uuid=gpu, since=at(since), now=at(t), lock=lock
    )


def test_idle_target_requires_live_continuous_samples_after_start(archive):
    sessions, tick = archive
    tick(1, 0)
    tick(3, 15)
    tick(5, 30, age=3)
    with sessions() as db:
        evidence = read(db)
        assert (evidence.first_seq, evidence.last_seq) == (1, 5)
        assert evidence.idle_since == at(2)
        assert evidence.observed_at == at(27)
        assert evidence == read(db, lock=True)
        assert read(db, since=1).idle_since == at(17)
        assert read(db, since=16) is None
        assert read(db, t=31) is None
        assert read(db, t=87) is None
        assert read(db, t=500) is None
        assert read(db, gpu="GPU-b") is None
        assert read(db, gpu="GPU-missing") is None
        assert not db.new and not db.deleted and not db.dirty


@pytest.mark.parametrize(
    "interruption",
    [
        {"busy": True},
        {"util": 1},
        {"memory": 65},
        {"missing": True},
        {"unknown": True},
        {"skip": True},
        {"error": True},
        {"age": 60},
        {"replay": True},
        {"delay": 62},
    ],
)
def test_restarts_after_busy_missing_heartbeat_failure_or_stale_frame(archive, interruption):
    sessions, tick = archive
    tick(1, 0)
    tick(3, 15)
    tick(5, 30, **interruption)
    # A missing sequence becomes observable only after a later one arrives.
    if not interruption.get("skip"):
        with sessions() as db:
            assert read(db, t=33) is None
    tick(7, 45)
    with sessions() as db:
        assert read(db, t=48) is None
    tick(9, 60)
    with sessions() as db:
        suffix = read(db, t=63)
        assert suffix.first_seq == 7 and suffix.idle_since == at(47)


def test_no_credit_for_cached_process_ranges_or_a_stale_gap(archive):
    sessions, tick = archive
    tick(1, 0)
    tick(3, 15, age=15)
    with sessions() as db:
        assert read(db, t=18) is None
    tick(5, 30)
    tick(7, 90)
    with sessions() as db:
        assert read(db, t=93) is None
    tick(9, 105)
    with sessions() as db:
        assert read(db, t=108).first_seq == 7


def test_backfilled_burst_and_clock_regression_are_not_live_time(archive):
    sessions, tick = archive
    tick(1, 0, delay=32)
    tick(3, 15, delay=17)
    tick(5, 30, delay=2)
    with sessions() as db:
        assert read(db) is None
    tick(7, 45)
    with sessions() as db:
        assert read(db, t=48).idle_since == at(32)
    tick(9, 42, delay=10)
    with sessions() as db:
        assert read(db, t=53) is None


def test_current_projection_must_match_committed_source(archive):
    sessions, tick = archive
    tick(1, 0)
    tick(3, 15)
    with sessions.begin() as db:
        gpu = db.get(GpuDevice, "GPU-a")
        assert read(db, lock=True)
        gpu.utilization_percent = 1
        db.flush()
        assert read(db, lock=True) is None
        gpu.utilization_percent = 0
        gpu.present = False
        db.flush()
        assert read(db, lock=True) is None


def test_idle_across_pages_uses_bounded_range_queries(archive):
    sessions, tick = archive
    for i in range(70):
        tick(1 + 2 * i, 15 * i)
    statements = []
    with sessions() as db:
        event.listen(
            db.connection(), "before_cursor_execute", lambda _c, _u, s, *_: statements.append(s)
        )
        evidence = read(db, t=1038)
        assert (evidence.first_seq, evidence.last_seq) == (1, 139)
        assert len(statements) == 3
        assert read(db, t=1038, since=910).first_seq == 123
        assert len(statements) == 5


def test_final_read_synchronizes_with_ingest_until_caller_commit(archive):
    sessions, tick = archive
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locking")
    tick(1, 0)
    tick(3, 15)
    lock = select(Node.id).where(Node.id == "node-a").with_for_update(nowait=True)
    with sessions.begin() as db:
        assert read(db, lock=True)
        with sessions() as concurrent, pytest.raises(DBAPIError) as failure:
            concurrent.scalar(lock)
        assert failure.value.orig.sqlstate == "55P03"
    with sessions() as concurrent:
        assert concurrent.scalar(lock) == "node-a"
