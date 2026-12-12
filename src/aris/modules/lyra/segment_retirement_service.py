"""Bounded segment analysis retirement follows completed original trace maintenance."""

from datetime import datetime, timedelta
from time import monotonic
from typing import Any
from uuid import UUID, uuid4, uuid5

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.segment_provenance import capture_segment_provenance
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementWorkRow
from aris.modules.lyra.segment_retirement_repo import SegmentSetRetirementRepository
from aris.modules.lyra.segment_retirement_schemas import SegmentSetRetirement, segment_tombstone
from aris.modules.lyra.segment_retirement_work_repo import SegmentSetRetirementWorkRepository
from aris.modules.lyra.segment_store_repo import ResidencySegmentRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_recording_pins import recording_needs_trace_in_transaction
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.trace_retirement_service import TraceArtifactMaintenance
from aris.modules.lyra.trace_retirement_work_repo import TraceRetirementWorkRepository
from aris.modules.lyra.week_retention_work_schemas import WeekRetentionWork


class SegmentSetArtifactMaintenance:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        traces: TraceArtifactMaintenance,
        *,
        enabled: bool = False,
    ) -> None:
        if sessions.kw.get("bind") is not traces.sessions.kw.get("bind") or (
            enabled and not traces.enabled
        ):
            raise ValueError("Segment retirement requires the same enabled trace maintenance")
        self.sessions, self.traces, self.enabled = sessions, traces, enabled
        self.plans, self.clock, self.wakeup = traces.plans, traces.clock, traces.wakeup

    def _now(self) -> datetime:
        return self.traces._now()

    @staticmethod
    def _begin(db: Session) -> None:
        TraceArtifactMaintenance._begin(db)

    def _parent(self, db: Session, id: UUID) -> tuple[WeekRetentionWork, TraceRetentionPlan]:
        work, plan = self.traces._parent(db, id)
        prior = TraceRetirementWorkRepository(db).get(id)
        if (
            prior is None
            or prior.state != "completed"
            or prior.scope_fingerprint != plan.fingerprint
        ):
            raise DomainError(
                "CONFLICT", "Original trace maintenance is incomplete or differs", 409
            )
        return work, plan

    def discover(self) -> int:
        if not self.enabled:
            return 0
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            repo = SegmentSetRetirementWorkRepository(db)
            count = 0
            for id in repo.undiscovered(tuple(self.plans)):
                work, plan = self._parent(db, id)
                if repo.get(id) is not None:
                    continue
                db.add(
                    SegmentSetRetirementWorkRow(
                        work_id=str(work.request.id),
                        scope_fingerprint=plan.fingerprint,
                        state="ready",
                        failures=0,
                        retired_count=0,
                        removed_bytes=0,
                        skipped_count=0,
                        after_revision=None,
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
            value = SegmentSetRetirementWorkRepository(db).next_due_at(tuple(self.plans))
            return utc(value) if value else None

    def recent(self) -> tuple[dict[str, Any], ...]:
        with self.sessions() as db:
            return SegmentSetRetirementWorkRepository(db).recent(tuple(self.plans))

    def failed_count(self) -> int:
        if not self.enabled:
            return 0
        with self.sessions() as db:
            return SegmentSetRetirementWorkRepository(db).failed_count(tuple(self.plans))

    def retry(self, work_id: UUID, expected_updated_at: datetime) -> None:
        if not self.enabled:
            raise DomainError("RETENTION_NOT_CONFIGURED", "Segment retirement is paused", 503)
        if expected_updated_at.utcoffset() is None:
            raise ValueError("Maintenance retry requires an aware timestamp")
        now = self._now()
        with self.sessions() as db:
            self._begin(db)
            row = SegmentSetRetirementWorkRepository(db).get(work_id)
            if row is None:
                raise DomainError("NOT_FOUND", "Segment maintenance not found", 404)
            work, plan = self._parent(db, work_id)
            if (
                row.scope_fingerprint != plan.fingerprint
                or row.state not in {"waiting", "failed"}
                or utc(row.updated_at) != utc(expected_updated_at)
                or now < utc(row.updated_at)
            ):
                raise DomainError("CONFLICT", "Segment maintenance progress changed", 409)
            row.state, row.failures, row.reason = "ready", 0, None
            row.updated_at, row.available_at = now, now
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor="system:lyra-maintenance",
                    action="lyra.segment_artifacts.retry_requested",
                    target=plan.source.node_id,
                    request_id="segment-retention-" + str(work_id),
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

    def run_once(self) -> dict[str, object]:
        if not self.enabled:
            return {"state": "idle", "retired": 0, "removed_bytes": 0}
        now, selected, stamp = self._now(), None, None
        deadline = monotonic() + 10
        try:
            with self.sessions() as db:
                self._begin(db)
                repo = SegmentSetRetirementWorkRepository(db)
                row = repo.next(tuple(self.plans), now)
                if row is None:
                    return {"state": "idle", "retired": 0, "removed_bytes": 0}
                selected = UUID(row.work_id)
                stamp = (utc(row.updated_at), row.retired_count, row.after_id, row.skipped_count)
                work, plan = self._parent(db, selected)
                if row.scope_fingerprint != plan.fingerprint or now < plan.eligible_at(
                    work.request.week
                ):
                    raise DomainError("CONFLICT", "Segment retention scope or period differs", 409)
                if row.after_id is None:
                    self.traces._checked_days(db, work, plan)
                candidates = repo.candidates(selected, row.after_revision)
                batch, consumed = [], 0
                for item in candidates:
                    if consumed + item[3] > 8 * 1024 * 1024:
                        break
                    consumed += item[3]
                    batch.append(item)
                if batch and recording_needs_trace_in_transaction(
                    db, tuple(item[1] for item in batch), deadline=deadline
                ):
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE",
                        "Unfinished recording still needs old segments",
                        503,
                    )
                originals = ResidencySegmentRepository(db)
                parents = TraceRetirementRepository(db).get_many(tuple(item[1] for item in batch))
                retiring = []
                count = removed = 0
                for id, record_id, revision, length in batch:
                    originals.lock("operation", str(id))
                    full, parent = originals.get(id), parents.get(record_id)
                    if full is None or parent is None:
                        raise DomainError(
                            "DEPENDENCY_UNAVAILABLE", "Old segment source disappeared", 503
                        )
                    originals.verify_index(full)
                    header = capture_segment_provenance(full)
                    if (
                        header.source_revision != revision
                        or parent.plan != plan
                        or parent.work_id != selected
                    ):
                        raise DomainError("CONFLICT", "Old segment scope differs", 409)
                    fields: dict[str, Any] = dict(
                        work_id=selected,
                        trace_retirement_id=parent.id,
                        trace_retirement_fingerprint=parent.fingerprint,
                        provenance=header,
                        retired_at=now,
                        original_canonical_bytes=length,
                    )
                    unchecked = SegmentSetRetirement.model_construct(**fields, fingerprint="0" * 64)
                    value = SegmentSetRetirement(
                        **fields, fingerprint=unchecked.content_fingerprint()
                    )
                    value.require_source(parent)
                    row.after_revision, row.after_id = revision, str(id)
                    saving = (
                        length
                        - len(canonical_trace(value).encode())
                        - len(segment_tombstone(value).encode())
                    )
                    if saving <= 0:
                        row.skipped_count += 1
                        continue
                    retiring.append(value)
                    count += 1
                    removed += saving
                if monotonic() >= deadline:
                    raise DomainError(
                        "RETRYABLE_DATABASE_ERROR", "Segment maintenance budget exceeded", 503
                    )
                if retiring:
                    SegmentSetRetirementRepository(db).append_many(tuple(retiring))
                row.retired_count += count
                row.removed_bytes += removed
                row.failures, row.reason, row.updated_at = 0, None, now
                row.state = "ready" if candidates else "completed"
                row.available_at = now if candidates else None
                db.add(
                    AuditEntry(
                        id=str(
                            uuid5(
                                selected,
                                "segment-batch/"
                                + str(row.after_id)
                                + ("/done" if not candidates else ""),
                            )
                        ),
                        actor="system:lyra-maintenance",
                        action="lyra.segment_artifacts.retired",
                        target=plan.source.node_id,
                        request_id="segment-retention-" + str(selected),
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
                raise DomainError(reason, "Segment maintenance is unavailable", 503) from None
            with self.sessions() as db:
                self._begin(db)
                current = SegmentSetRetirementWorkRepository(db).get(selected)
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
