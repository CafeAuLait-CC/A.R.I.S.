"""Shared public readers for consolidated quota evidence and reservation admission."""

from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.history_service import NodeUserHistoryService
from aris.core.access.service import AccessService
from aris.modules.lyra.current_period_service import CurrentPeriodCoverageService
from aris.modules.lyra.current_session_service import CurrentCapturedSessionService
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.lyra.quota_capture_service import CurrentQuotaCaptureService
from aris.modules.lyra.session_occupancy_service import SessionOccupancyService
from aris.modules.nova.policy_enforcement_schemas import PolicyEnforcementRuntime
from aris.modules.nova.quota_admission import FormalQuotaAdmissionService
from aris.modules.vega.target_service import VegaTargetService
from aris.modules.vega.usage_span import VegaUsageSpans


def current_period_reader(
    sessions: sessionmaker[Session],
    *,
    clock: Callable[[], datetime] | None = None,
    totals_reader: IndexedUsageHistoryService | None = None,
) -> CurrentPeriodCoverageService:
    return CurrentPeriodCoverageService(
        sessions,
        clock=clock,
        totals_reader=totals_reader,
        current_sessions=CurrentCapturedSessionService(
            IndexedUsageHistoryService(sessions, clock=clock, timeout_ms=6000),
            SessionOccupancyService(
                VegaUsageSpans(), NodeUserHistoryService(sessions, clock=clock)
            ),
            clock=clock,
        ),
    )


def formal_quota_admission(
    sessions: sessionmaker[Session],
    targets: VegaTargetService,
    runtime: PolicyEnforcementRuntime | None,
    *,
    clock: Callable[[], datetime] | None = None,
) -> FormalQuotaAdmissionService | None:
    if runtime is None:
        return None
    captures = CurrentQuotaCaptureService(
        IndexedUsageHistoryService(sessions, clock=clock),
        current_period_reader(sessions, clock=clock),
        tuple(
            node.coverage_schedule.configuration
            for node in runtime.nodes
            if node.coverage_schedule is not None
        ),
        clock=clock,
    )
    return FormalQuotaAdmissionService(
        runtime, captures, targets, roles=AccessService(sessions), clock=clock
    )
