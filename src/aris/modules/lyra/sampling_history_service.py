"""Authorized, finite GPU health scans with durable progress and no normal-sample log."""

from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.modules.lyra.gpu_presence_repo import GpuPresenceRepository
from aris.modules.lyra.gpu_presence_schemas import GpuPresenceHistory, GpuPresenceIncident
from aris.modules.lyra.retention_capture_service import require_pending_source_in_transaction
from aris.modules.lyra.sampling_history import (
    advance_sampling_history,
    advance_sampling_with_presence,
    initial_sampling_position,
)
from aris.modules.lyra.sampling_history_repo import SamplingHistoryRepository
from aris.modules.lyra.sampling_history_schemas import SamplingIncident, SamplingScanResult
from aris.modules.vega.gpu_hardware_schemas import GpuHardwareBatchQuery
from aris.modules.vega.gpu_hardware_service import VegaGpuHardwareObservations
from aris.modules.vega.usage_archive_schemas import (
    MAX_ARCHIVE_SEQ,
    UsageArchiveHeadQuery,
    UsageArchiveQuery,
)
from aris.modules.vega.usage_archive_service import VegaUsageArchive


class SamplingHistoryService:
    def __init__(
        self,
        archive: VegaUsageArchive,
        hardware: VegaGpuHardwareObservations,
        *,
        presence_enabled: bool = False,
    ) -> None:
        if archive.sessions is not hardware.sessions:
            raise ValueError("GPU health sources require the same database session factory")
        self.archive, self.hardware, self.sessions = archive, hardware, archive.sessions
        self.access = AccessService(self.sessions)
        if type(presence_enabled) is not bool:
            raise ValueError("Presence capture requires an explicit boolean")
        self.presence_enabled = presence_enabled

    @staticmethod
    def _permission(actor: ActorContext, source: UsageArchiveHeadQuery) -> AccessRequest:
        return AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_all",
            scope=AccessScope(type="node", id=source.node_id),
        )

    def scan_next(
        self,
        actor: ActorContext,
        source: UsageArchiveHeadQuery,
        *,
        first_seq: int,
        max_messages: int = 128,
        max_gap_seconds: int = 180,
    ) -> SamplingScanResult:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        source = UsageArchiveHeadQuery.model_validate(source.model_dump(mode="json"))
        if (
            type(first_seq) is not int
            or not 1 <= first_seq <= MAX_ARCHIVE_SEQ
            or type(max_messages) is not int
            or not 1 <= max_messages <= 128
            or type(max_gap_seconds) is not int
            or not 1 <= max_gap_seconds <= 3600
        ):
            raise DomainError("VALIDATION_ERROR", "Choose a bounded GPU sampling source", 422)
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN IMMEDIATE"))
                transaction_budget(db, 100, 1000, 10000)
                permission = self._permission(actor, source)
                self.access.require_in_transaction(db, permission)
                repo = SamplingHistoryRepository(db)
                repo.lock(source)
                previous = repo.position(source)
                current = previous or initial_sampling_position(source, first_seq, max_gap_seconds)
                if current.presence is not None and not self.presence_enabled:
                    raise DomainError(
                        "CONFLICT",
                        "GPU presence capture must keep its matching scanner enabled",
                        409,
                    )
                if (current.first_seq, current.max_gap_seconds) != (first_seq, max_gap_seconds):
                    raise DomainError("CONFLICT", "GPU sampling source range differs", 409)
                head = self.archive.head_in_transaction(db, source).highest_committed_seq
                if current.through_seq > head:
                    raise DomainError(
                        "CONFLICT", "GPU sampling source begins beyond the archive", 409
                    )
                selected = min(head, current.through_seq + max_messages)
                missing = None
                incidents: tuple[SamplingIncident, ...] = ()
                presence_incidents: tuple[GpuPresenceIncident, ...] = ()
                if selected > current.through_seq:
                    require_pending_source_in_transaction(db, source, current.through_seq + 1)
                    page = self.archive.reporting_page_in_transaction(
                        db,
                        UsageArchiveQuery(
                            **source.model_dump(),
                            after_seq=current.through_seq,
                            through_seq=selected,
                            limit=max_messages,
                        ),
                    )
                    references = []
                    expected = current.through_seq + 1
                    for item in page.reports:
                        if item.seq != expected:
                            break
                        references.append(item)
                        expected += 1
                    missing = expected if expected <= selected else None
                    telemetry = tuple(item for item in references if item.kind == "telemetry")
                    hardware = (
                        self.hardware.batch_in_transaction(
                            db, GpuHardwareBatchQuery(references=telemetry)
                        ).observations
                        if telemetry
                        else ()
                    )
                    if references:
                        if self.presence_enabled:
                            current, incidents, presence_incidents = advance_sampling_with_presence(
                                current, tuple(references), hardware, now=datetime.now(UTC)
                            )
                        else:
                            current, incidents = advance_sampling_history(
                                current, tuple(references), hardware, now=datetime.now(UTC)
                            )
                elif previous is None:
                    require_pending_source_in_transaction(db, source, current.through_seq + 1)
                if previous is None or current != previous:
                    repo.save(previous, current, incidents)
                    if current.presence is not None:
                        db.flush()
                        GpuPresenceRepository(db).save(current.presence, presence_incidents)
                        db.flush()
                        if repo.position(source) != current:
                            raise DomainError(
                                "DEPENDENCY_UNAVAILABLE",
                                "Presence history and source progress differ",
                                503,
                            )
                self.access.require_in_transaction(db, permission)
                commit_owned_transaction(db)
                return SamplingScanResult(
                    source=source,
                    first_seq=first_seq,
                    through_seq=current.through_seq,
                    archive_head=head,
                    state="missing"
                    if missing is not None
                    else "more"
                    if current.through_seq < head
                    else "caught_up",
                    missing_seq=missing,
                    incidents_changed=len(incidents),
                    presence_incidents_changed=len(presence_incidents),
                )
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "GPU sampling history is unavailable", 503
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "GPU sampling source history is inconsistent", 503
            ) from None

    def presence_latest(
        self,
        actor: ActorContext,
        source: UsageArchiveHeadQuery,
        *,
        limit: int = 16,
        before: tuple[int, str] | None = None,
    ) -> GpuPresenceHistory:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        source = UsageArchiveHeadQuery.model_validate(source.model_dump(mode="json"))
        if (
            type(limit) is not int
            or not 1 <= limit <= 33
            or (
                before is not None
                and (
                    len(before) != 2
                    or type(before[0]) is not int
                    or not 1 <= before[0] <= MAX_ARCHIVE_SEQ
                    or type(before[1]) is not str
                    or not 1 <= len(before[1]) <= 128
                )
            )
        ):
            raise DomainError("VALIDATION_ERROR", "Choose a bounded GPU presence history page", 422)
        permission = self._permission(actor, source)
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.access.require_in_transaction(db, permission)
                position = SamplingHistoryRepository(db).position(source)
                captured = position.presence if position else None
                result = GpuPresenceHistory(
                    first_seq=captured.first_seq if captured else None,
                    through_seq=position.through_seq if position else 0,
                    last_confirmed_at=captured.last_point.sampled_at
                    if captured and captured.last_point
                    else None,
                    records=GpuPresenceRepository(db).latest(source, limit=limit, before=before)
                    if captured
                    else (),
                )
            with self.sessions() as db:
                self.access.require_in_transaction(db, permission)
            return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "GPU presence history is unavailable", 503
            ) from None

    def latest(
        self,
        actor: ActorContext,
        source: UsageArchiveHeadQuery,
        *,
        limit: int = 16,
        before_seq: int | None = None,
    ) -> tuple[SamplingIncident, ...]:
        actor = ActorContext.model_validate(actor.model_dump(mode="json"))
        source = UsageArchiveHeadQuery.model_validate(source.model_dump(mode="json"))
        if (
            type(limit) is not int
            or not 1 <= limit <= 33
            or (
                before_seq is not None
                and (type(before_seq) is not int or not 1 <= before_seq <= MAX_ARCHIVE_SEQ)
            )
        ):
            raise DomainError("VALIDATION_ERROR", "Choose a bounded GPU incident page", 422)
        permission = self._permission(actor, source)
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                self.access.require_in_transaction(db, permission)
                records = SamplingHistoryRepository(db).latest(
                    source, limit=limit, before_seq=before_seq
                )
            # A separate current read also observes revocation during historical reads.
            with self.sessions() as db:
                self.access.require_in_transaction(db, permission)
            return records
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "GPU sampling history is unavailable", 503
            ) from None
