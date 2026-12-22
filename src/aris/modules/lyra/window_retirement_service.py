"""Expire legacy windows after their original work and summary evidence are complete."""

from datetime import datetime, timedelta
from itertools import batched
from time import monotonic
from typing import Any
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import calendar_boundaries, utc
from aris.modules.lyra.build_seal_repo import BuildSealRepository, checked_build_seal
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_rollup import roll_up_saved_coverage
from aris.modules.lyra.daily_aggregate_schemas import source_summary_fingerprint
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.day_provenance import original_shared_inventory
from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
from aris.modules.lyra.segment_retirement_service import SegmentSetArtifactMaintenance
from aris.modules.lyra.segment_retirement_work_repo import SegmentSetRetirementWorkRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.trace_retirement_service import TraceArtifactMaintenance
from aris.modules.lyra.week_retention_work_schemas import WeekRetentionWork
from aris.modules.lyra.window_provenance import capture_window_provenance
from aris.modules.lyra.window_reader_schemas import SavedWindowView
from aris.modules.lyra.window_retirement_models import WindowDetailRetirementWorkRow
from aris.modules.lyra.window_retirement_repo import WindowDetailRetirementRepository
from aris.modules.lyra.window_retirement_schemas import WindowDetailRetirement, window_tombstone
from aris.modules.lyra.window_retirement_work_repo import WindowDetailRetirementWorkRepository
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow


def _sealed_handoff_prefix(
    db: Session, original: StoredUsageWindow, plan: TraceRetentionPlan
) -> bool:
    """Only the fixed predecessor named by this successor is protected across methods."""
    window = original.window
    closure = AccountingClosureRepository(db).get(window.configuration.trace.consumer_id)
    if closure is None:
        return False
    handoff = closure.successor.handoff
    return (
        handoff is not None
        and closure.predecessor == window.configuration
        and closure.successor.trace == plan.trace
        and handoff.snapshot_id == original.request.id
        and handoff.snapshot_fingerprint == original.fingerprint
        and handoff.ledger == window.ledger
        and window.source_prefix_complete
        and window.query.owner_id is None
        and window.query.node_id == plan.source.node_id
        and window.query.start_at == handoff.prefix_start_at
        and window.query.end_at == handoff.cutover.compute_observed_at
    )


class WindowDetailMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        segments: SegmentSetArtifactMaintenance,
        *,
        enabled: bool = False,
    ) -> None:
        if sessions.kw.get("bind") is not segments.sessions.kw.get("bind") or (
            enabled and not segments.enabled
        ):
            raise ValueError(
                "Window detail retirement requires the same enabled segment maintenance"
            )
        self.sessions, self.segments, self.enabled = sessions, segments, enabled
        self.traces = segments.traces
        self.plans, self.clock, self.wakeup = segments.plans, segments.clock, segments.wakeup

    def _now(self) -> datetime:
        return self.traces._now()

    @staticmethod
    def _begin(db: Session) -> None:
        TraceArtifactMaintenance._begin(db)

    def _parent(self, db: Session, id: UUID) -> tuple[WeekRetentionWork, TraceRetentionPlan]:
        work, plan = self.segments._parent(db, id)
        prior = SegmentSetRetirementWorkRepository(db).get(id)
        if (
            prior is None
            or prior.state != "completed"
            or prior.scope_fingerprint != plan.fingerprint
        ):
            raise DomainError(
                "CONFLICT", "Original segment maintenance is incomplete or differs", 409
            )
        return work, plan

    def discover(self) -> int:
        if not self.enabled:
            return 0
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            repo = WindowDetailRetirementWorkRepository(db)
            count = 0
            for id in repo.undiscovered(tuple(self.plans)):
                work, plan = self._parent(db, id)
                if repo.get(id) is not None:
                    continue
                db.add(
                    WindowDetailRetirementWorkRow(
                        work_id=str(work.request.id),
                        scope_fingerprint=plan.fingerprint,
                        state="ready",
                        failures=0,
                        retired_count=0,
                        removed_bytes=0,
                        skipped_count=0,
                        after_id=None,
                        created_at=now,
                        updated_at=now,
                        available_at=now,
                        reason=None,
                    )
                )
                count += 1
            commit_owned_transaction(db)
            return count

    def next_due_at(self) -> datetime | None:
        if not self.enabled:
            return None
        with self.sessions() as db:
            value = WindowDetailRetirementWorkRepository(db).next_due_at(tuple(self.plans))
            return utc(value) if value else None

    def recent(self) -> tuple[dict[str, Any], ...]:
        with self.sessions() as db:
            return WindowDetailRetirementWorkRepository(db).recent(tuple(self.plans))

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return WindowDetailRetirementWorkRepository(db).failed_count(tuple(self.plans))

    def retry(self, work_id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Window detail retirement is paused", 503)
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Maintenance retry requires an aware timestamp")
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            row = WindowDetailRetirementWorkRepository(db).get(work_id)
            if row is None:
                raise DomainError("NOT_FOUND", "Window detail maintenance not found", 404)
            work, plan = self._parent(db, work_id)
            if (
                row.scope_fingerprint != plan.fingerprint
                or row.state not in {"waiting", "failed"}
                or utc(row.updated_at) != utc(expected_updated_at)
                or now < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Window detail maintenance progress changed", 409)
            row.state, row.failures, row.reason = "ready", 0, None
            row.updated_at, row.available_at = now, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor="system:lyra-maintenance",
                    action="lyra.window_details.retry_requested",
                    target=plan.source.node_id,
                    request_id="window-detail-retention-" + str(work_id),
                    recorded_at=now,
                    changes={
                        "work_id": str(work_id),
                        "previous_updated_at": expected_updated_at.isoformat(),
                    },
                )
            )
            if self.wakeup is not None:
                self.wakeup(db, str(work.request.plan_id))
            commit_owned_transaction(db)

    @staticmethod
    def _retire_one(
        db: Session,
        work: WeekRetentionWork,
        plan: TraceRetentionPlan,
        id: UUID,
        length: int,
        now: datetime,
    ) -> int | None:
        original = UsageWindowRepository(db).get(id)
        if original is None:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Original historical window disappeared", 503
            )
        if original.consolidation is not None:
            return None  # Consolidated days use their original dedicated retirement path.
        if (
            original.window.query.timezone != plan.timezone
            or original.window.source.query != plan.source
        ):
            raise DomainError("CONFLICT", "Historical window uses a different source calendar", 409)
        if original.window.configuration.trace != plan.trace:
            if _sealed_handoff_prefix(db, original, plan):
                # Historical reads still require this exact window after raw retirement.
                return None
            raise DomainError("CONFLICT", "Historical window uses a different source calendar", 409)
        query = original.window.query
        local_day = query.start_at.astimezone(ZoneInfo(query.timezone)).date()
        if (query.start_at, query.end_at) == calendar_boundaries(
            local_day, local_day, query.timezone
        ):
            inventory = original_shared_inventory(original)
            if inventory is not None and inventory.count:
                # A different plan's completed week cannot authorize erasing
                # an independent original day. Its own review may still need both bodies.
                return None
        seals = BuildSealRepository(db)
        seal = seals.for_snapshot(id)
        if seal is not None:
            CoverageBuildRepository(db).lock(seal.plan_id)
        build = CoverageBuildRepository(db).get(seal.plan_id) if seal else None
        if (
            seal is None
            or build is None
            or checked_build_seal(db, build, original) != seal
            or seals.remaining_revisions(build.request.id)
            or any(seals.has_manifest(group) for group in batched(seal.proofs, 128))
        ):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE",
                "Complete and retire original window working proofs first",
                503,
            )
        header, window = capture_window_provenance(original), original.window
        view = SavedWindowView(
            id=id,
            query=window.query,
            created_at=original.created_at,
            captured_at=window.read_at,
            detail_scope="node",
            coverage=window.coverage,
            source_prefix_complete=window.source_prefix_complete,
            recorded_microseconds=window.recorded_microseconds,
            verified_usage_microseconds=window.verified_usage_microseconds,
            total_usage_microseconds=window.total_usage_microseconds,
            covered_gpu_microseconds=window.covered_gpu_microseconds,
            unknown_gpu_microseconds=window.unknown_gpu_microseconds,
            uncovered_gpu_microseconds=window.uncovered_gpu_microseconds,
            cells=window.cells,
            source_fingerprint=window.source.fingerprint,
            snapshot_fingerprint=original.fingerprint,
        )
        summary = roll_up_saved_coverage(view, "day")
        rollups = DailyUsageRollupRepository(db)
        existing = rollups.get(plan.source.node_id, (id,)).get(id)
        if existing is not None and source_summary_fingerprint(existing) != summary.fingerprint:
            raise DomainError("CONFLICT", "Historical window has a different original summary", 409)
        fields: dict[str, Any] = dict(
            work_id=work.request.id,
            work_fingerprint=work.request.fingerprint,
            plan=plan,
            week=work.request.week,
            report_fingerprint=work.request.report_fingerprint,
            provenance=header,
            rollup_fingerprint=summary.fingerprint,
            rollup_created=existing is None,
            build_plan_id=build.request.id,
            build_seal_fingerprint=seal.fingerprint,
            parent_completed_at=work.updated_at,
            retired_at=now,
        )
        unchecked = WindowDetailRetirement.model_construct(**fields, fingerprint="0" * 64)
        value = WindowDetailRetirement(**fields, fingerprint=unchecked.content_fingerprint())
        if length != header.original_canonical_bytes:
            raise DomainError("CONFLICT", "Historical window byte length changed", 409)
        saving = (
            length - len(canonical_trace(value).encode()) - len(window_tombstone(value).encode())
        )
        if existing is None:
            saving -= len(canonical_trace(summary).encode())
        rollups.insert(summary)
        WindowDetailRetirementRepository(db).append(value)
        return saving

    def run_once(self) -> dict[str, Any]:
        if not self.enabled:
            return {"state": "idle", "retired": 0, "removed_bytes": 0}
        now, selected, stamp = self._now(), None, None
        deadline = monotonic() + 10
        try:
            with self.sessions() as db:
                self._begin(db)
                repo = WindowDetailRetirementWorkRepository(db)
                row = repo.next(tuple(self.plans), now)
                if row is None:
                    return {"state": "idle", "retired": 0, "removed_bytes": 0}
                selected = UUID(row.work_id)
                stamp = (utc(row.updated_at), row.retired_count, row.after_id, row.skipped_count)
                work, plan = self._parent(db, selected)
                if row.scope_fingerprint != plan.fingerprint or now < plan.eligible_at(
                    work.request.week
                ):
                    raise DomainError("CONFLICT", "Window retention scope or period differs", 409)
                start, end = self.traces._checked_days(db, work, plan)
                candidates = repo.candidates(
                    node_id=plan.source.node_id,
                    start_at=start,
                    end_at=end,
                    captured_before=work.updated_at,
                    after_id=row.after_id,
                )
                batch: list[tuple[UUID, int]] = []
                consumed = 0
                for item in candidates:
                    if len(batch) >= 2 or consumed + item[1] > 8 * 1024 * 1024:
                        break
                    consumed += item[1]
                    batch.append(item)
                if candidates and not batch:
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE",
                        "Historical window exceeds the maintenance budget",
                        503,
                    )
                count = removed = 0
                for id, length in batch:
                    if monotonic() >= deadline:
                        raise DomainError(
                            "RETRYABLE_DATABASE_ERROR", "Window maintenance budget exceeded", 503
                        )
                    saving = self._retire_one(db, work, plan, id, length, now)
                    row.after_id = str(id)
                    if saving is not None:
                        count += 1
                        removed += saving
                        # The next candidate can autoflush this cursor. Keep its
                        # counters consistent with receipts already in this transaction.
                        row.retired_count += 1
                        row.removed_bytes += saving
                    else:
                        row.skipped_count += 1
                row.failures, row.reason, row.updated_at = 0, None, now
                row.state = "ready" if candidates else "completed"
                row.available_at = now if candidates else None
                db.add(
                    AuditEntry(
                        id=str(
                            uuid5(
                                selected,
                                "window-detail-batch/"
                                + str(row.after_id)
                                + ("/done" if not candidates else ""),
                            )
                        ),
                        actor="system:lyra-maintenance",
                        action="lyra.window_details.retired",
                        target=plan.source.node_id,
                        request_id="window-detail-retention-" + str(selected),
                        recorded_at=now,
                        changes={
                            "work_id": str(selected),
                            "retired": count,
                            "removed_bytes": removed,
                            "completed": row.state == "completed",
                        },
                    )
                )
                commit_owned_transaction(db)
                return {
                    "state": row.state,
                    "retired": count,
                    "removed_bytes": removed,
                    "reason": None,
                }
        except (DomainError, DBAPIError) as error:
            reason = error.code if isinstance(error, DomainError) else database_failure(error)
            if selected is None or stamp is None:
                raise DomainError(reason, "Window detail maintenance is unavailable", 503) from None
            with self.sessions() as db:
                self._begin(db)
                current = WindowDetailRetirementWorkRepository(db).get(selected)
                if (
                    current is not None
                    and current.state in {"ready", "waiting"}
                    and (
                        utc(current.updated_at),
                        current.retired_count,
                        current.after_id,
                        current.skipped_count,
                    )
                    == stamp
                ):
                    current.failures += 1
                    current.state = (
                        "waiting"
                        if current.failures < 3
                        and reason in {"DEPENDENCY_UNAVAILABLE", "RETRYABLE_DATABASE_ERROR"}
                        else "failed"
                    )
                    current.reason, current.updated_at = reason, now
                    current.available_at = (
                        now + timedelta(seconds=60 * 2 ** (current.failures - 1))
                        if current.state == "waiting"
                        else None
                    )
                    commit_owned_transaction(db)
                    return {
                        "state": current.state,
                        "reason": reason,
                        "retired": 0,
                        "removed_bytes": 0,
                    }
            return {"state": "lost_claim", "retired": 0, "removed_bytes": 0}
