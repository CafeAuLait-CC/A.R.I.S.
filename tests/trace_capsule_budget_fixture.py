"""Large capsule candidates built exclusively through original public maintenance."""

import json
from uuid import uuid4

import pytest

from aris.apps.composition.closed_ledger_retention import authoritative_closed_days
from aris.apps.composition.verified_week_retention import retire_next_verified_week_batch
from aris.core.commands.schemas import ActorContext
from aris.modules.lyra.acceptance_retirement_service import AcceptanceArtifactMaintenance
from aris.modules.lyra.closed_ledger_service import ClosedLedgerMaintenance
from aris.modules.lyra.daily_aggregate_service import DailyAggregateArtifactMaintenance
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.segment_retirement_service import SegmentSetArtifactMaintenance
from aris.modules.lyra.trace_capsule_service import TraceCapsuleDetailMaintenance
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConsumeContext,
    UsageTraceConsumeRequest,
)
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.trace_retirement_service import TraceArtifactMaintenance
from aris.modules.vega.payload_retirement_schemas import PayloadRetirementContext
from tests.test_derivation_retirement import prepared
from tests.test_ledger_operation_retirement import append_future_sampling


def _complete(service, *, label, maximum=64):
    for _ in range(maximum):
        value = service.run_once()
        assert value["state"] in {"ready", "completed"}, json.dumps(value)
        if value["state"] == "completed":
            return
    pytest.fail(label + " did not complete its bounded original work")


def closed_budget_capsules(state, monkeypatch, original_recording):
    """Same five values as closed_capsules; all sources and receipts are genuine.

    Intended indirect inputs:430 samples,7000s source/seed receipt, original pump
    source_limit8/ticks192 and16 health scans. At least one full128-entry ledger
    segment closes genuinely; smaller ledgers correctly retain their source pins.
    Existing small fixture defaults remain unchanged.
    """
    append_future_sampling(state[0], state[1], state[5], state[4], state[6], monkeypatch)
    records = original_recording[0].evidence.records
    monkeypatch.setattr(records, "clock", lambda: state[5]["now"])
    records.consume(
        UsageTraceConsumeContext(request_id="budget-protected-original-consumer"),
        UsageTraceConsumeRequest(
            id=uuid4(),
            expected_configuration_fingerprint=records.configuration.fingerprint,
            expected_revision=records.position().revision,
            through_seq=records.position().after_seq + 8,
            limit=8,
        ),
    )
    schedules, definition, incoming, graph, clock, derivations = prepared(state)
    assert derivations.discover() == 1
    _complete(derivations, label="Original derivation retirement")
    accepted = AcceptanceArtifactMaintenance(
        schedules.sessions, tuple(derivations.plans.values()), enabled=True, clock=schedules.clock
    )
    assert accepted.discover() == 1
    _complete(accepted, label="Original acceptance retirement")
    for _ in range(32):
        outcome = retire_next_verified_week_batch(
            schedules,
            definition,
            PayloadRetirementContext(request_id="budget-original-source"),
            week=incoming.week,
            expected_report_fingerprint=incoming.expected_report_fingerprint,
        )
        if outcome.state != "retired":
            break
    else:
        pytest.fail("Original raw source retirement did not complete")
    trace_plan = TraceRetentionPlan.model_validate(
        {
            **next(iter(derivations.plans.values())).model_dump(),
            "trace": definition.configuration.trace,
        }
    )
    traces = TraceArtifactMaintenance(
        schedules.sessions, (trace_plan,), enabled=True, clock=schedules.clock
    )
    assert traces.discover() == 1
    segments = SegmentSetArtifactMaintenance(schedules.sessions, traces, enabled=True)
    assert segments.discover() == 0
    _complete(traces, label="Trace source retirement")
    assert segments.discover() == 1
    _complete(segments, label="Segment source retirement")
    plans = tuple(
        DerivationRetentionPlan.model_validate(p.model_dump(exclude={"trace"}))
        for p in traces.plans.values()
    )
    aggregates = DailyAggregateArtifactMaintenance(
        schedules.sessions, plans, enabled=True, clock=schedules.clock
    )
    assert aggregates.discover() == 1
    _complete(aggregates, label="Daily aggregate successors")
    closed = ClosedLedgerMaintenance(
        schedules.sessions,
        plans,
        {
            definition.id: ActorContext(
                actor_id=definition.calendar.owner_id, request_id="budget-trace-capsules"
            )
        },
        enabled=True,
        clock=schedules.clock,
        authoritative_days=lambda db, proof: authoritative_closed_days(
            db, schedules, definition, proof
        ),
    )
    assert closed.discover() == 1
    for _ in range(32):
        value = closed.step()
        assert value["state"] in {"ready", "completed"}, json.dumps(value)
        if value["state"] == "completed":
            break
    else:
        pytest.fail("Closed ledger prefix did not complete real proof-bound work")
    capsules = TraceCapsuleDetailMaintenance(schedules.sessions, traces, enabled=True)
    return schedules, definition, graph.pump.pipelines[0], clock, capsules
