from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker

from aris.core.contracts import DomainError
from aris.modules.vega import arrival_service
from aris.modules.vega.arrival_service import ArrivalReader, ArrivalWindow
from aris.modules.vega.repo import VegaRepository
from tests.test_heartbeat import beat, heartbeat
from tests.test_telemetry import batch, post


def test_arrivals_are_observation_scoped_metadata_only_and_half_open(client):
    engine = client.app.state.engine
    original = batch(seq=1, seconds_ago=90)
    middle = heartbeat(seq=2, seconds_ago=65)
    last = batch(seq=3, seconds_ago=50)
    assert post(client, original).status_code == 200
    assert beat(client, middle).status_code == 200
    assert post(client, last).status_code == 200
    query = ArrivalWindow(
        node_id="node-a",
        start_at=original["observed_at"],
        end_at=last["observed_at"],
        threshold_seconds=30,
    )
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement.lower())

    reader = ArrivalReader(sessionmaker(engine))
    event.listen(engine, "before_cursor_execute", capture)
    try:
        report = reader.read(query)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert report.telemetry.retained_messages == report.heartbeat.retained_messages == 1
    assert report.telemetry.over_threshold == report.heartbeat.received_after_window == 1
    assert report.telemetry.first_observed_at == query.start_at
    assert report.heartbeat.largest_observation_spacing_ms is None
    assert report.availability == report.payload_freshness == "not_assessed"
    assert not any(
        "payload" in s or s.startswith(("insert", "delete", "update")) for s in statements
    )
    window_lookups = [s for s in statements if "from agent_messages" in s]
    assert len(window_lookups) == 1 and "limit" in window_lookups[0]
    assert all(
        k in window_lookups[0] for k in ("agent_id", "node_id", "observed_at", "received_at")
    )
    assert all(k not in report.model_dump_json() for k in ("agent-a", "gpu_uuid", "seq"))
    empty = reader.read(
        query.model_copy(
            update={"end_at": query.start_at, "start_at": query.start_at - timedelta(hours=1)}
        )
    )
    assert empty.telemetry.p50_ms is empty.heartbeat.p95_ms is None
    with pytest.raises(DomainError, match="Unknown reporting node"):
        reader.read(query.model_copy(update={"node_id": "unknown"}))


def test_clock_skew_exact_threshold_and_out_of_order_observations(client, monkeypatch):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    window = ArrivalWindow(
        node_id="node-a", start_at=start, end_at=start + timedelta(hours=1), threshold_seconds=30
    )
    reader = ArrivalReader(sessionmaker(client.app.state.engine))
    rows = [
        (
            "telemetry",
            start + timedelta(seconds=i),
            start + timedelta(seconds=i, microseconds=delay),
        )
        for i, delay in ((50, -1), (10, 30000000), (25, 30000001), (10, 5))
    ]
    rows.append(("unknown", start, start))
    monkeypatch.setattr(VegaRepository, "arrival_metadata", lambda *args: rows)
    report = reader.read(window)
    stats = report.telemetry
    assert stats.retained_messages == 4 and stats.negative_clock_deltas == 1
    assert stats.max_apparent_clock_lead_ms == 0.001 and stats.nonnegative_samples == 3
    assert stats.over_threshold == 1 and stats.within_threshold == 2
    assert stats.p50_ms == 30000 and stats.p95_ms == stats.max_ms == 30000.001
    assert stats.largest_observation_spacing_ms == 25000 and report.other_messages == 1
    monkeypatch.setattr(arrival_service, "MAX_OBSERVATIONS", 4)
    with pytest.raises(DomainError, match="shorter interval"):
        reader.read(window)


def test_arrival_reader_rechecks_invalid_and_future_ranges(client):
    now = datetime.now(UTC)
    query = ArrivalWindow(
        node_id="node-a", start_at=now - timedelta(hours=25), end_at=now, threshold_seconds=1
    )
    reader = ArrivalReader(sessionmaker(client.app.state.engine), clock=lambda: now)
    for changes in (
        {"start_at": now},
        {"start_at": now - timedelta(hours=27)},
        {"end_at": now + timedelta(seconds=1)},
        {"end_at": now.replace(tzinfo=None)},
        {"threshold_seconds": True},
    ):
        with pytest.raises(ValueError):
            reader.read(query.model_copy(update=changes))


def test_pg_service_owns_readonly_repeatable_snapshot(client, monkeypatch):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL read transaction")
    original = VegaRepository.arrival_metadata

    def checked(self, *args):
        assert self.session.scalar(text("SHOW transaction_read_only")) == "on"
        assert self.session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        return original(self, *args)

    monkeypatch.setattr(VegaRepository, "arrival_metadata", checked)
    assert beat(client, heartbeat(1, 5)).status_code == 200
    now = datetime.now(UTC)
    result = ArrivalReader(sessionmaker(engine)).read(
        ArrivalWindow(
            node_id="node-a", start_at=now - timedelta(minutes=1), end_at=now, threshold_seconds=30
        )
    )
    assert result.heartbeat.within_threshold == 1 and not result.telemetry.retained_messages


def test_internal_gaps_keep_clocks_separate_and_exclude_edges(client, monkeypatch):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    window = ArrivalWindow(
        node_id="node-a",
        start_at=start,
        end_at=start + timedelta(seconds=600),
        threshold_seconds=30,
    )

    def at(seconds):
        return start + timedelta(seconds=seconds)

    rows = [
        ("telemetry", at(obs), at(received))
        for obs, received in ((95, 120), (0, -1), (30, 60), (30, 61), (61, 60), (125, 600))
    ]
    rows.append(("heartbeat", at(10), at(15)))
    monkeypatch.setattr(VegaRepository, "arrival_metadata", lambda *args: rows)
    report = ArrivalReader(sessionmaker(client.app.state.engine)).read(window)
    obs = report.telemetry.observation_spacing
    assert (obs.internal_intervals, obs.over_threshold, obs.excess_ms) == (5, 2, 5000)
    assert [item.spacing_ms for item in obs.longest_over_threshold] == [34000, 31000]
    recv = report.telemetry.in_window_receipt_spacing
    assert (recv.internal_intervals, recv.over_threshold, recv.excess_ms) == (3, 1, 29000)
    assert recv.longest_over_threshold[0].previous_at == at(61)
    assert recv.longest_over_threshold[0].next_at == at(120)
    assert report.heartbeat.observation_spacing.excess_ms is None
    assert report.heartbeat.in_window_receipt_spacing.internal_intervals == 0
    assert report.availability == "not_assessed"


def test_spacing_retains_five_examples_in_stable_order_and_counts_all_intervals():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    window = ArrivalWindow(
        node_id="node-a", start_at=start, end_at=start + timedelta(hours=1), threshold_seconds=30
    )
    assert arrival_service._stats(window, []).observation_spacing.excess_ms is None
    limit = timedelta(seconds=30)
    step = limit + timedelta(microseconds=1)
    stats = arrival_service._stats(
        window, [(start + n * step, start + n * limit) for n in reversed(range(8))]
    )
    obs = stats.observation_spacing
    assert (obs.over_threshold, obs.excess_ms) == (7, 0.007)
    assert [item.previous_at for item in obs.longest_over_threshold] == [
        start + n * step for n in range(5)
    ]
    assert stats.in_window_receipt_spacing.excess_ms == 0
    assert stats.in_window_receipt_spacing.longest_over_threshold == ()
