"""Public saved-day source status, without copying or rebuilding its intervals."""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.history_service import NodeUserHistoryService
from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerCheck, CapturedLedgerWindow
from aris.modules.lyra.captured_ledger_service import check_captured_ledger
from aris.modules.lyra.day_provenance import DaySnapshotProvenance, capture_day_provenance
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.residency_attribution import ResidencyAttributionService
from aris.modules.lyra.retention_service import daily_archive_freeze
from aris.modules.lyra.shared_day_evidence import (
    SharedDayEvidence,
    SharedDayEvidenceRequest,
    collect_shared_day_evidence,
)
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_provenance import WindowSnapshotProvenance
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow
from aris.modules.vega.usage_archive_schemas import UsageArchiveFreeze
from aris.modules.vega.usage_archive_service import VegaUsageArchive


class SavedDaySourceQuery(IntervalContract):
    node_id: str = Field(min_length=1, max_length=128)
    snapshot_id: UUID
    expected_snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    include_session_context: bool = Field(strict=True)


class SavedDaySourceStatus(IntervalContract):
    query: SavedDaySourceQuery
    header: DaySnapshotProvenance
    archive_freeze: UsageArchiveFreeze
    ledger_check: CapturedLedgerCheck
    interval_details_retained: bool = Field(strict=True)
    read_at: AwareDatetime

    @model_validator(mode="after")
    def bound_source(self) -> "SavedDaySourceStatus":
        query, header, check = self.query, self.header, self.ledger_check
        if (
            query.snapshot_id != header.snapshot_id
            or query.expected_snapshot_fingerprint != header.snapshot_fingerprint
            or query.node_id != header.query.node_id
            or check.node_id != query.node_id
            or (check.start_at, check.end_at) != (header.query.start_at, header.query.end_at)
            or check.anchor != header.ledger
            or check.configuration_fingerprint != header.configuration.fingerprint
            or self.archive_freeze
            != daily_archive_freeze(header, include_session_context=query.include_session_context)
            or self.read_at < header.created_at
        ):
            raise ValueError("Saved-day status differs from its exact source capture")
        return self


class SavedDaySourcesService:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions, self.access = sessions, AccessService(sessions)
        self.clock = clock or (lambda: datetime.now(UTC))

    def require_shared_review(self, db: Session, actor: ActorContext, node_id: str) -> None:
        scope = AccessScope(type="node", id=node_id)
        for permission in ("usage.read_all", "usage.correct_reports"):
            self.access.require_in_transaction(
                db, AccessRequest(user_id=actor.actor_id, permission=permission, scope=scope)
            )

    def shared_evidence_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        request: SharedDayEvidenceRequest,
        *,
        protect_originals: bool = False,
    ) -> SharedDayEvidence:
        request = SharedDayEvidenceRequest.model_validate(request.model_dump())
        self.require_shared_review(db, actor, request.node_id)
        saved = UsageWindowRepository(db).retained(request.snapshot_id)
        if saved is None:
            raise DomainError("NOT_FOUND", "Saved reporting day was not found", 404)
        if not isinstance(saved, StoredUsageWindow):
            raise DomainError(
                "USAGE_DETAIL_EXPIRED", "The original shared intervals have expired", 410
            )
        if saved.created_at > self.clock():
            raise DomainError("CONFLICT", "The review clock precedes the original capture", 409)
        archive = VegaUsageArchive(self.sessions, clock=self.clock)
        if protect_originals:
            if saved.window.query.node_id != request.node_id:
                raise DomainError("CONFLICT", "Original day belongs to another node", 409)
            archive.protect_source_in_transaction(
                db, saved.window.source.query, after_seq=request.first_seq - 1
            )
        identities = NodeUserHistoryService(self.sessions, clock=self.clock)
        result = collect_shared_day_evidence(
            db,
            request,
            saved,
            archive,
            ResidencyAttributionService(self.sessions, identities),
        )
        self.require_shared_review(db, actor, request.node_id)
        return result

    def read_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        query: SavedDaySourceQuery,
        *,
        freeze_ledger: bool = False,
    ) -> SavedDaySourceStatus:
        actor = ActorContext(actor_id=actor.actor_id, request_id=actor.request_id)
        query = SavedDaySourceQuery.model_validate(query.model_dump(mode="json"))
        access = AccessRequest(
            user_id=actor.actor_id,
            permission="usage.read_all",
            scope=AccessScope(type="node", id=query.node_id),
        )
        self.access.require_in_transaction(db, access)
        saved = UsageWindowRepository(db).retained(query.snapshot_id)
        if saved is None:
            raise DomainError("NOT_FOUND", "Saved reporting day was not found", 404)
        if isinstance(saved, WindowSnapshotProvenance):
            raise DomainError(
                "USAGE_DETAIL_EXPIRED", "Use this historical window's saved summary", 410
            )
        retained = isinstance(saved, StoredUsageWindow)
        header = capture_day_provenance(saved) if isinstance(saved, StoredUsageWindow) else saved
        if (
            header.query.node_id != query.node_id
            or header.snapshot_fingerprint != query.expected_snapshot_fingerprint
        ):
            raise DomainError("CONFLICT", "Saved day source binding differs", 409)
        if freeze_ledger:
            UsageLedgerRepository(db).lock("node", query.node_id, timeout_ms=None)
        windows = tuple(
            CapturedLedgerWindow(
                gpu_uuid=gpu,
                start_at=header.query.start_at,
                end_at=header.query.end_at,
                head=header.ledger,
            )
            for gpu in header.configuration.gpu_uuids
        )
        check = check_captured_ledger(
            db, header.query, header.configuration, header.ledger, windows
        )
        self.access.require_in_transaction(db, access)
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("Saved day source clock requires a timezone")
        if now < header.created_at:
            raise DomainError("CONFLICT", "Saved day source clock precedes capture", 409)
        return SavedDaySourceStatus(
            query=query,
            header=header,
            archive_freeze=daily_archive_freeze(
                saved, include_session_context=query.include_session_context
            ),
            ledger_check=check,
            interval_details_retained=retained,
            read_at=now,
        )
