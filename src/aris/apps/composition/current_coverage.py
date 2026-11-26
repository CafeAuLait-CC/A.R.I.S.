"""Explicit assembly for source-driven current-day coverage."""

from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.history_service import NodeUserHistoryService
from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
from aris.modules.lyra.coverage_service import ProcessingCoverageService
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.current_coverage_service import (
    CurrentCoverageCoordinator,
    CurrentCoverageRuntimeConfig,
)
from aris.modules.lyra.trace_attestation_service import TraceAttestationService
from aris.modules.lyra.trace_consumer_service import UsageTraceConsumerService
from aris.modules.vega.usage_archive_service import VegaUsageArchive
from aris.modules.vega.usage_service import VegaUsageObservations


def build_current_coverage(
    sessions: sessionmaker[Session],
    config: CurrentCoverageRuntimeConfig,
    *,
    clock: Callable[[], datetime] | None = None,
) -> CurrentCoverageCoordinator:
    archive = VegaUsageArchive(sessions, clock=clock)
    facts = VegaUsageObservations(sessions)
    services = []
    for node in config.nodes:
        trace = UsageTraceConsumerService(
            sessions, archive, facts, configuration=node.trace, clock=clock
        )
        proofs = TraceAttestationService(sessions, trace, clock=clock)
        coverage = ProcessingCoverageService(
            sessions,
            proofs,
            archive,
            NodeUserHistoryService(sessions),
            configuration=node,
            clock=clock,
        )
        services.append(CoverageStreamService(CoverageFragmentService(coverage)))
    return CurrentCoverageCoordinator(sessions, config, tuple(services), clock=clock)
