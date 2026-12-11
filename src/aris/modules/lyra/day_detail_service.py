"""Expire an already checked day's large body under the current work lease."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import batched
from uuid import UUID, uuid5

from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.modules.lyra.build_seal_repo import BuildSealRepository, checked_build_seal
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_day_retirement_repo import lock_coverage_day_source
from aris.modules.lyra.coverage_fragment_repo import CoverageFragmentRepository
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.day_detail_schemas import (
    DayDetailMaintenanceContext,
    DayDetailRetirementReceipt,
    DayDetailRetirementResult,
    DayDetailTarget,
    RetireDayDetail,
    detail_tombstone,
)
from aris.modules.lyra.day_provenance import capture_day_provenance
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow

ExpireDayRefreshes = Callable[
    [Session, StoredUsageWindow, DayDetailRetirementReceipt, Callable[[], None]], None
]


class DayDetailMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plan_ids: tuple[UUID, ...],
        *,
        enabled: bool = False,
        keep_complete_weeks: int = 1,
        clock: Callable[[], datetime] | None = None,
        expire_refreshes: ExpireDayRefreshes | None = None,
    ) -> None:
        if not 1 <= len(plan_ids) <= 8 or len(set(plan_ids)) != len(plan_ids):
            raise ValueError("Day detail maintenance requires explicit unique reporting plans")
        if type(keep_complete_weeks) is not int or not 1 <= keep_complete_weeks <= 52:
            raise ValueError("Day detail retention requires one to 52 complete weeks")
        self.sessions, self.plan_ids, self.enabled = sessions, plan_ids, enabled
        self.keep_complete_weeks = keep_complete_weeks
        self.clock = clock or (lambda: datetime.now(UTC))
        self.expire_refreshes = expire_refreshes

    @staticmethod
    def _finished_build(db: Session, target: DayDetailTarget, saved: StoredUsageWindow) -> None:
        plan = CoverageBuildRepository(db).get(target.build_plan_id)
        if saved.consolidation is not None:
            if plan is not None or saved.consolidation.build_plan_id != target.build_plan_id:
                raise DomainError(
                    "CONFLICT", "Consolidated day has different build provenance", 409
                )
            return  # Its journal is an independent source, not a replay build's working proofs.
        if plan is None or (
            plan.window_id != target.snapshot_id
            or plan.request.query != saved.window.query
            or plan.configuration != saved.window.configuration
            or plan.source != saved.window.source
            or plan.request.ledger != saved.window.ledger
            or plan.identity_revision != saved.window.identity_revision
            or plan.request.prefix_checkpoint != saved.window.prefix_checkpoint
        ):
            raise DomainError("CONFLICT", "Day detail build provenance differs", 409)
        seal = checked_build_seal(db, plan, saved)
        if seal is None:
            if plan.target_revision != plan.start_revision or saved.request.manifests:
                raise DomainError("CONFLICT", "Complete and seal the day build first", 409)
            return
        repo = BuildSealRepository(db)
        if repo.remaining_revisions(plan.request.id) or any(
            repo.has_manifest(group) for group in batched(seal.proofs, 128)
        ):
            raise DomainError("CONFLICT", "Working proofs still depend on day detail", 409)

    def retire_in_transaction(
        self,
        db: Session,
        context: DayDetailMaintenanceContext,
        target: DayDetailTarget,
        *,
        checked_shared_source: UUID | None = None,
    ) -> DayDetailRetirementResult:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Day detail retirement is paused", 503)
        context = DayDetailMaintenanceContext.model_validate(context.model_dump(mode="json"))
        target = DayDetailTarget.model_validate(target.model_dump(mode="json"))
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("Day detail maintenance clock requires a timezone")
        now = now.astimezone(UTC)
        work = RetentionWorkRepository(db).get(target.work_id, for_update=True)
        if work is None or work.request.plan_id not in self.plan_ids:
            raise DomainError("PERMISSION_DENIED", "Day detail is outside this worker", 403)
        if (
            work.request.source.node_id != target.node_id
            or work.request.week != target.week
            or work.request.report_fingerprint != target.expected_report_fingerprint
        ):
            raise DomainError("CONFLICT", "Day detail differs from the selected work", 409)
        repo = DayDetailRepository(db)
        previous = repo.completed(target.snapshot_id)
        if previous is not None:
            prior_target = DayDetailTarget.model_validate(
                previous.request.model_dump(
                    exclude={
                        "id",
                        "keep_complete_weeks",
                        "expected_provenance_fingerprint",
                    }
                )
            )
            if (
                prior_target != target
                or previous.request.keep_complete_weeks != self.keep_complete_weeks
            ):
                raise DomainError("CONFLICT", "Retired day has a different source binding", 409)
            return DayDetailRetirementResult(receipt=previous, duplicate=True)
        if (
            work.state != "running"
            or work.stage != "details"
            or work.lease_token != context.lease_token
            or work.lease_expires_at is None
            or work.lease_expires_at <= now
            or work.detail.get("proof_day_index") != 7
        ):
            raise DomainError("CONFLICT", "Day detail work lease or proof stage changed", 409)
        saved = UsageWindowRepository(db).get(target.snapshot_id)
        if saved is None or saved.fingerprint != target.expected_snapshot_fingerprint:
            raise DomainError("CONFLICT", "Day detail snapshot differs", 409)
        refreshes = saved.consolidation.refreshes if saved.consolidation is not None else ()
        if refreshes:
            if self.expire_refreshes is None:
                raise DomainError(
                    "RETENTION_NOT_CONFIGURED", "Report refresh retirement is not configured", 503
                )
            lock_coverage_day_source(db, saved.window.configuration.fingerprint, shared=False)
            originals = CoverageFragmentRepository(db).get_many(
                tuple(row.request.id for row in refreshes)
            )
            if originals != {row.request.id: row for row in refreshes}:
                raise DomainError("CONFLICT", "Original report refresh source differs", 409)
        header = capture_day_provenance(saved)
        if (
            header.shared_inventory is not None
            and header.shared_inventory.count
            and target.snapshot_id != checked_shared_source
        ):
            raise DomainError(
                "SHARED_DAY_DETAIL_REQUIRED", "Shared interval detail still requires review", 409
            )
        request = RetireDayDetail(
            **target.model_dump(),
            id=uuid5(target.work_id, "day-detail/" + str(target.snapshot_id)),
            keep_complete_weeks=self.keep_complete_weeks,
            expected_provenance_fingerprint=header.fingerprint,
        )
        if now < request.eligible_at:
            raise DomainError("CONFLICT", "Day detail is still in its retained natural weeks", 409)
        bounds = calendar_boundaries(target.week, target.week + timedelta(days=6), target.timezone)
        summary = (
            DailyUsageRollupRepository(db)
            .get(target.node_id, (target.snapshot_id,))
            .get(target.snapshot_id)
        )
        if (
            header.query.node_id != target.node_id
            or header.source.query != work.request.source
            or header.query.timezone != target.timezone
            or not bounds[0] <= header.query.start_at < header.query.end_at <= bounds[-1]
            or summary is None
            or summary.fingerprint != target.expected_rollup_fingerprint
            or summary.snapshot_fingerprint != saved.fingerprint
            or summary.query != saved.window.query
            or summary.grain != "day"
            or summary.detail_scope != "node"
            or len(summary.buckets) != 1
            or summary.verified_usage_microseconds != saved.window.verified_usage_microseconds
        ):
            raise DomainError("CONFLICT", "Retained day summary differs from its source", 409)
        self._finished_build(db, target, saved)
        existing = repo.provenance(target.snapshot_id)
        if existing is None:
            repo.append_provenance(header, target.expected_rollup_fingerprint, saved_at=now)
        elif existing != header:
            raise DomainError("CONFLICT", "Retained source header differs", 409)
        draft = DayDetailRetirementReceipt.model_construct(
            request=request,
            authorizing_lease=context.lease_token,
            retired_at=now,
            original_canonical_bytes=header.original_canonical_bytes,
            replacement_canonical_bytes=len(detail_tombstone(request).encode()),
            fingerprint="0" * 64,
        )
        receipt = DayDetailRetirementReceipt.model_validate(
            {
                **draft.model_dump(mode="json"),
                "fingerprint": draft.content_fingerprint(),
            }
        )
        if refreshes:
            assert self.expire_refreshes is not None
            self.expire_refreshes(db, saved, receipt, lambda: repo.retire(receipt))
        else:
            repo.retire(receipt)
        changes = {
            "snapshot_id": str(target.snapshot_id),
            "receipt_fingerprint": receipt.fingerprint,
            "original_canonical_bytes": receipt.original_canonical_bytes,
            "replacement_canonical_bytes": receipt.replacement_canonical_bytes,
        }
        if refreshes:
            changes["retired_refreshes"] = len(refreshes)
        db.add(
            AuditEntry(
                id=str(uuid5(request.id, "audit")),
                actor="lyra-day-detail-maintenance",
                action="lyra.day_detail.retired",
                target=target.node_id,
                request_id=context.request_id,
                recorded_at=now,
                changes=changes,
            )
        )
        return DayDetailRetirementResult(receipt=receipt, duplicate=False)
