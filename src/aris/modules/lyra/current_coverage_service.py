"""A bounded fair source coordinator; no background timers, admission or ledger writes."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from uuid import uuid5
from zoneinfo import ZoneInfo

from pydantic import Field, JsonValue, model_validator
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessContract
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_prefix import StreamSourcePrefixService
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_schemas import (
    AdvanceCoverageStream,
    CoverageStreamState,
    CreateCoverageStream,
)
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.source_prefix_schemas import AdvanceSourcePrefix
from aris.modules.lyra.trace_attestation_repo import TraceAttestationRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext


class CurrentCoverageRuntimeConfig(AccessContract):
    enabled: bool = Field(default=False, strict=True)
    timezone: str = Field(min_length=1, max_length=128)
    start_day: date
    nodes: tuple[ProcessingCoverageConfiguration, ...] = Field(min_length=1, max_length=8)
    settlement_lag_batches: int = Field(default=1, ge=1, le=4, strict=True)
    settlement_method_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def scoped(self) -> "CurrentCoverageRuntimeConfig":
        try:
            ZoneInfo(self.timezone)
        except (KeyError, ValueError):
            raise ValueError("Current coverage requires an IANA calendar timezone") from None
        if (
            len({node.trace.node_id for node in self.nodes}) != len(self.nodes)
            or len({node.trace.consumer_id for node in self.nodes}) != len(self.nodes)
        ) or any(node.method != "indexed_sampled_residency_edges" for node in self.nodes):
            raise ValueError("Current coverage requires explicit unique indexed node sources")
        return self


class CurrentCoverageCoordinator:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        config: CurrentCoverageRuntimeConfig,
        services: tuple[CoverageStreamService, ...],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.sessions, self.config = sessions, config
        self.clock = clock or (lambda: datetime.now(UTC))
        self.index = 0
        self.services = {
            service.coverage.configuration.trace.node_id: service
            for service in services
            if service.coverage.configuration is not None
        }
        if len(self.services) != len(services) or {
            node.trace.node_id: node for node in config.nodes
        } != {key: service.coverage.configuration for key, service in self.services.items()}:
            raise ValueError("Current coverage services differ from their configured nodes")

    def _day(self, at: datetime) -> date:
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("Current coverage clock requires timezone")
        return at.astimezone(ZoneInfo(self.config.timezone)).date()

    def _owned(self, state: CoverageStreamState, node: ProcessingCoverageConfiguration) -> bool:
        query = state.plan.request.query
        day = self._day(query.start_at)
        return (
            state.plan.configuration == node
            and day >= self.config.start_day
            and query == coverage_day_query(node.trace.node_id, day, self.config.timezone)
            and state.plan.request.id == coverage_day_id(node.fingerprint, query)
        )

    def _ensure(self, node: ProcessingCoverageConfiguration, day: date) -> CoverageStreamState:
        service = self.services[node.trace.node_id]
        query = coverage_day_query(node.trace.node_id, day, self.config.timezone)
        id = coverage_day_id(node.fingerprint, query)
        try:
            state = service.exact(id)
            if not self._owned(state, node):
                raise DomainError("CONFLICT", "Current coverage day binding differs", 409)
            return state
        except DomainError as error:
            if error.code != "NOT_FOUND":
                raise
        with self.sessions() as db:
            revision = UsageTraceRepository(db).position(node.trace).revision
            prefix = SourcePrefixRepository(db).eligible(node.trace, query.start_at, revision)
        return service.create(
            UsageTraceConsumeContext(request_id="current-coverage-day"),
            CreateCoverageStream(
                id=id,
                query=query,
                expected_configuration_fingerprint=node.fingerprint,
                prefix_checkpoint=prefix.reference() if prefix else None,
            ),
        )

    def _select(
        self, node: ProcessingCoverageConfiguration, today: date
    ) -> CoverageStreamState | None:
        with self.sessions() as db:
            repo = CoverageStreamRepository(db)
            ids = RetentionRepository(db).pending_coverage_stream_ids(node.trace.node_id, 65)
            if len(ids) > 64:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Current coverage inventory exceeds its budget", 503
                )
            pending = []
            for id in ids:
                state = repo.get(id)
                if state is None:
                    raise DomainError("CONFLICT", "Coverage day disappeared", 409)
                if self._owned(state, node):
                    pending.append(state)
            if pending:
                return min(pending, key=lambda state: state.plan.request.query.start_at)
            recent_ids = repo.recent_ids(node.trace.node_id, node.trace.consumer_id, 8)
            latest = None
            for id in recent_ids:
                state = repo.get(id)
                if state is not None and self._owned(state, node):
                    latest = state
                    break
        if latest is None:
            return (
                self._ensure(node, self.config.start_day)
                if today >= self.config.start_day
                else None
            )
        if latest.position.covered_until != latest.plan.request.query.end_at:
            raise DomainError("CONFLICT", "Current coverage progress is detached", 409)
        day = self._day(latest.plan.request.query.end_at)
        return self._ensure(node, day) if day <= today else None

    def _prefix(
        self, node: ProcessingCoverageConfiguration, state: CoverageStreamState, *, force: bool
    ) -> bool:
        if state.position.source is None:
            return False
        with self.sessions() as db:
            previous = SourcePrefixRepository(db).latest(node.trace, state.position.source.revision)
        reference = previous.reference() if previous else None
        through = reference.through_revision if reference else 0
        base = state.plan.request.prefix_checkpoint
        if base is not None and through < base.through_revision:
            reference = base
            through = base.through_revision
        remaining = state.position.source.revision - through
        if remaining <= 0 or (remaining < 8 and not force):
            return False
        request = AdvanceSourcePrefix(
            id=uuid5(
                state.plan.request.id,
                "prefix/"
                + str(through)
                + "/"
                + (reference.fingerprint if reference else "initial"),
            ),
            expected_configuration_fingerprint=node.trace.fingerprint,
            previous=reference,
            limit=8,
        )
        StreamSourcePrefixService(self.services[node.trace.node_id]).advance(
            UsageTraceConsumeContext(request_id="current-coverage-prefix"),
            state.plan.request.id,
            request,
        )
        return True

    def _settlement(
        self, node: ProcessingCoverageConfiguration, state: CoverageStreamState
    ) -> str | None:
        with self.sessions() as db:
            if CoverageStreamRepository(db).recording_work_pending(
                node.trace.node_id,
                node.recording.fingerprint,
                self.config.settlement_method_fingerprint,
            ):
                return "waiting_recording"
            latest = UsageTraceRepository(db).position(node.trace).revision
            next_revision = state.position.source.revision + 1 if state.position.source else 1
            if next_revision > latest:
                return "waiting_source"
            if next_revision <= latest - self.config.settlement_lag_batches:
                return None
            proof = TraceAttestationRepository(db).at_revision(
                node.trace.consumer_id, next_revision
            )
            record = UsageTraceRepository(db).get(proof.request.record_id) if proof else None
            if record is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Current coverage source is unavailable", 503
                )
            # A fully closed/idle batch needs no future open-run tail measurement.
            if record.after_residency is not None and record.after_residency.open_runs:
                return "waiting_settlement"
            return None

    def run_once(self) -> dict[str, JsonValue]:
        if not self.config.enabled:
            return {"state": "paused", "made_progress": False, "quota_usage_available": False}
        node = self.config.nodes[self.index]
        self.index = (self.index + 1) % len(self.config.nodes)
        now = self.clock()
        today = self._day(now)
        due = coverage_day_query(
            node.trace.node_id,
            max(today + timedelta(days=1), self.config.start_day),
            self.config.timezone,
        ).start_at
        state = self._select(node, today)
        if state is None:
            return {
                "state": "future_day",
                "node_id": node.trace.node_id,
                "made_progress": False,
                "next_due_at": due.isoformat(),
                "quota_usage_available": False,
            }
        service = self.services[node.trace.node_id]
        # Register tomorrow before releasing today's floor. A crash between the
        # commits leaves extra protection, never an unprotected source gap.
        prefix_progress = self._prefix(node, state, force=now >= state.plan.request.query.end_at)
        if now >= state.plan.request.query.end_at:
            self._ensure(node, self._day(state.plan.request.query.end_at))
        waiting = self._settlement(node, state)
        if waiting is not None:
            return {
                "state": waiting,
                "node_id": node.trace.node_id,
                "stream_id": str(state.plan.request.id),
                "revision": state.position.revision,
                "processed_until": state.position.covered_until.isoformat(),
                "made_progress": prefix_progress,
                "next_due_at": due.isoformat(),
                "quota_usage_available": False,
            }
        request = AdvanceCoverageStream(
            id=uuid5(state.plan.request.id, "step/" + state.position.fingerprint),
            stream_id=state.plan.request.id,
            expected_stream_fingerprint=state.plan.fingerprint,
            expected_revision=state.position.revision,
            expected_position_fingerprint=state.position.fingerprint,
        )
        result = service.advance(
            UsageTraceConsumeContext(request_id="current-coverage-source"), request
        )
        prefix_progress |= self._prefix(node, result.state, force=result.status == "window_reached")
        return {
            "state": result.status,
            "node_id": node.trace.node_id,
            "stream_id": str(state.plan.request.id),
            "revision": result.state.position.revision,
            "processed_until": result.state.position.covered_until.isoformat(),
            "has_unknown": result.state.position.has_unknown,
            "requires_rebuild": result.state.position.requires_rebuild,
            "made_progress": result.status == "advanced" or prefix_progress,
            "next_due_at": due.isoformat(),
            "quota_usage_available": False,
        }
