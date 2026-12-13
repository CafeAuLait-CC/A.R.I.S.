"""One normal prepared family after actual pipeline leaf retirement; parents stay."""

from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Literal, NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.derived_log_retention import registered_progress_consumers
from aris.apps.composition.retention_retry import RETENTION_WAKE_CHANNEL
from aris.core.child_log_schemas import ChildLogFact, ChildLogGroup, ChildLogPolicy
from aris.core.child_log_service import ChildLogMaintenance
from aris.core.commands.budgets import (
    database_failure,
    owned_transaction_budget,
    transaction_budget,
)
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.db_wakeup import notify_database_work
from aris.core.progress_log_recovery import ProgressLogRecovery
from aris.core.progress_log_schemas import ProgressLogScope
from aris.core.relay.schemas import EventSelector
from aris.core.time import natural_week_start_utc, utc
from aris.modules.lyra.pipeline_log_reader import ClosedPreparedLogReader, PreparedLogSnapshot
from aris.modules.lyra.recording_pipeline_schemas import recording_pipeline_child_id
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.usage_intervals import IntervalContract

PRIMARY = "lyra.usage.stable_source_batch_prepared"
SEGMENT = "lyra.usage.residency_segments_recorded"
POLICY = ChildLogPolicy(
    primary_type=PRIMARY,
    parent_types=(SEGMENT,),
    context_fingerprint="91" * 32,
    version_receipts=False,
)


class PreparedMetadata(IntervalContract):
    batch_id: UUID
    consumer_id: str
    revision: int = Field(ge=1, strict=True)
    first_seq: int = Field(ge=1, strict=True)
    last_seq: int = Field(ge=1, strict=True)
    run_count: int = Field(ge=0, le=16, strict=True)
    tracked_count: int = Field(ge=0, le=16, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    quota_usage_available: Literal[False]


def original_groups(
    facts: tuple[ChildLogFact, ...], rejected: frozenset[str]
) -> tuple[ChildLogGroup, ...]:
    by_id: dict[str, list[ChildLogFact]] = defaultdict(list)
    for fact in facts:
        by_id[fact.event.aggregate_id].append(fact)
    groups = []
    for fact in facts:
        e = fact.event
        if e.event_type != PRIMARY:
            continue
        try:
            data = PreparedMetadata.model_validate(e.payload)
            parent_id = recording_pipeline_child_id(data.batch_id, "segments")
            parents = by_id.get(str(parent_id), [])
            if (
                e.aggregate_id in rejected
                or str(parent_id) in rejected
                or len(by_id[e.aggregate_id]) != 1
                or len(parents) != 1
                or data.tracked_count != data.run_count
                or data.last_seq < data.first_seq
                or e.aggregate_type != "stable_usage_pipeline_batch"
                or e.aggregate_version != 1
                or e.aggregate_id != str(data.batch_id)
                or e.causation_id != data.batch_id
            ):
                continue
            parent = parents[0]
            p = parent.event
            if (
                p.event_type != SEGMENT
                or p.aggregate_type != "usage_residency_segments"
                or p.aggregate_version != 1
                or p.causation_id != recording_pipeline_child_id(data.batch_id, "attestation")
                or p.payload.get("record_id") != str(parent_id)
                or p.payload.get("attestation_id") != str(p.causation_id)
                or p.payload.get("consumer_id") != data.consumer_id
                or (p.actor, p.correlation_id) != (e.actor, e.correlation_id)
                or p.recorded_at > e.recorded_at
            ):
                continue
            groups.append(ChildLogGroup(primary=fact, parents=(parent,)))
        except (ValueError, TypeError, KeyError):
            continue
    return tuple(sorted(groups, key=lambda g: str(g.primary.event.event_id)))


class PreparedCandidatePage(NamedTuple):
    groups: tuple[ChildLogGroup, ...]
    after: UUID | None
    more: bool
    scanned: int


class PreparedLogRetention:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        plans: tuple[TraceRetentionPlan, ...],
        *,
        enabled: bool = False,
        clock: Callable[[], datetime],
        subscribers: Callable[[], tuple[EventSelector, ...]] = registered_progress_consumers,
    ) -> None:
        self.sessions, self.enabled, self.clock = sessions, enabled, clock
        self.reader = ClosedPreparedLogReader(plans)
        self.core = ChildLogMaintenance(POLICY, subscribers)
        self.recovery = ProgressLogRecovery(self.core.failure_count, self.core.completed)
        self.pending: dict[
            str, tuple[PreparedLogSnapshot, ProgressLogScope, tuple[ChildLogGroup, ...] | None]
        ] = {}
        self.failures: dict[str, int] = {}
        self.available: dict[str, datetime] = {}
        self.scan_epoch: str | None = None
        self.scan_cursor: tuple[date, UUID] | None = None
        self.scan_active = False
        self.discovery_more = False
        self.discovery_blocked_count = 0
        self.discovery_attention_reason: str | None = None
        self.inventory_cursor: dict[str, tuple[UUID | None, int]] = {}
        self.inventory_more: set[str] = set()
        self.notifications = 0
        self.scan_notification = 0

    def _scope(self, snapshot: PreparedLogSnapshot) -> ProgressLogScope:
        before = datetime.fromisoformat(
            natural_week_start_utc(
                snapshot.proof.receipt.completed_at.isoformat(),
                snapshot.plan.timezone,
                snapshot.plan.keep_complete_weeks,
            )
        )
        return ProgressLogScope(
            id=uuid5(
                NAMESPACE_URL,
                "aris.core.prepared-progress:" + snapshot.fingerprint + POLICY.fingerprint,
            ),
            policy_fingerprint=POLICY.fingerprint,
            aggregate_id=snapshot.plan.source.node_id,
            through_version=snapshot.retired_count,
            before=before,
            source_evidence_fingerprint=snapshot.fingerprint,
        )

    def discover(self) -> int:
        if not self.enabled:
            return 0
        count = 0
        with (
            self.sessions() as db,
            db.begin(),
            owned_transaction_budget(db, 1000, 2000, 10000),
        ):
            epoch = self.reader.discovery_epoch(db, now=utc(self.clock()))
            self.discovery_more = False
            if not self.scan_active:
                if epoch == self.scan_epoch and self.scan_notification == self.notifications:
                    return 0
                self.scan_epoch, self.scan_cursor, self.scan_active = epoch, None, True
                self.scan_notification = self.notifications
                self.discovery_blocked_count = 0
                self.discovery_attention_reason = None
            # An epoch change does not rewind an active scan and starve later weeks.
            page = self.reader.work_page(db, self.scan_cursor)
            for _, id in page:
                try:
                    snapshot = self.reader.snapshot_in_transaction(db, id, now=utc(self.clock()))
                except DomainError as error:
                    if error.code != "USAGE_SOURCE_TOO_LARGE":
                        raise
                    # An unproved old source is pinned, never marked completed.
                    # Advance this finite page; only a real epoch change reopens it.
                    self.discovery_blocked_count += 1
                    self.discovery_attention_reason = error.code
                    continue
                if snapshot is None:
                    continue
                scope = self.recovery.current(db, self._scope(snapshot))
                key = str(scope.id)
                if key in self.pending or self.core.completed(db, scope):
                    continue
                for old, (old_snapshot, _, _) in list(self.pending.items()):
                    if old_snapshot.proof.receipt.work_id == id:
                        self.pending.pop(old)
                        self.available.pop(old, None)
                        self.failures.pop(old, None)
                        self.inventory_cursor.pop(old, None)
                        self.inventory_more.discard(old)
                self.pending[key] = (snapshot, scope, None)
                self.failures[key] = self.core.failure_count(db, scope)
                if self.failures[key] < 3:
                    self.available[key] = utc(self.clock())
                    count += 1
            if len(page) == 2:
                self.scan_cursor = page[-1]
                self.discovery_more = True
            else:
                self.scan_active, self.scan_cursor = False, None
                self.discovery_more = (
                    self.reader.discovery_epoch(db, now=utc(self.clock())) != self.scan_epoch
                    or self.scan_notification != self.notifications
                )
        return count

    def retry_work(self, work_id: UUID, expected_fingerprint: str) -> ProgressLogScope:
        if not self.enabled:
            raise DomainError("CONFLICT", "Prepared progress cleanup is disabled", 409)
        with (
            self.sessions() as db,
            db.begin(),
            owned_transaction_budget(db, 1000, 2000, 10000),
        ):
            snapshot = self.reader.snapshot_in_transaction(db, work_id, now=utc(self.clock()))
            if snapshot is None:
                raise DomainError(
                    "CONFLICT", "Original prepared progress source is unavailable", 409
                )
            base = self._scope(snapshot)
            previous = self.recovery.current(db, base)
            current = self.recovery.retry_in_transaction(
                db, base, previous.id, expected_fingerprint
            )
            notify_database_work(db, RETENTION_WAKE_CHANNEL, str(snapshot.plan.plan_id))
            commit_owned_transaction(db)
            return current

    def retry_notified(self) -> None:
        self.notifications += 1

    def next_due_at(self) -> datetime | None:
        return min(self.available.values()) if self.enabled and self.available else None

    def failed_count(self) -> int:
        return sum(f >= 3 for f in self.failures.values())

    def _candidates(
        self,
        db: Session,
        snapshot: PreparedLogSnapshot,
        scope: ProgressLogScope,
        *,
        after: UUID | None = None,
        scanned: int = 0,
    ) -> PreparedCandidatePage:
        page = self.reader.source_page(db, snapshot, after)
        ids = page[:128]
        if scanned + len(page) > 65536:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Pipeline log source inventory is bounded", 503
            )
        groups: tuple[ChildLogGroup, ...] = ()
        if ids:
            targets = tuple(
                str(v) for id in ids for v in (id, recording_pipeline_child_id(id, "segments"))
            )
            facts, rejected = self.core.facts(db, scope, ids=targets)
            groups = original_groups(facts, rejected)
        return PreparedCandidatePage(
            groups, ids[-1] if ids else after, len(page) > 128, scanned + len(ids)
        )

    def run_once(self) -> dict[str, str | int]:
        key = (
            next((k for k, due in self.available.items() if due <= utc(self.clock())), None)
            if self.enabled
            else None
        )
        if key is None:
            return {"state": "idle"}
        snapshot, scope, candidates = self.pending[key]
        try:
            if candidates is None:
                with (
                    self.sessions() as db,
                    db.begin(),
                    owned_transaction_budget(db, 1000, 2000, 10000),
                ):
                    if (
                        self.reader.snapshot_in_transaction(
                            db, snapshot.proof.receipt.work_id, now=utc(self.clock())
                        )
                        != snapshot
                        or self.recovery.current(db, self._scope(snapshot)) != scope
                    ):
                        raise DomainError(
                            "PROGRESS_PREFIX_CHANGED", "Prepared source advanced", 409
                        )
                    page = self._candidates(
                        db,
                        snapshot,
                        scope,
                        after=self.inventory_cursor.get(key, (None, 0))[0],
                        scanned=self.inventory_cursor.get(key, (None, 0))[1],
                    )
                    candidates = page.groups
                self.inventory_cursor[key] = (page.after, page.scanned)
                if page.more:
                    self.inventory_more.add(key)
                else:
                    self.inventory_more.discard(key)
                self.pending[key] = (snapshot, scope, candidates)
            batch, remaining = candidates[:32], candidates[32:]
            with (
                self.sessions() as db,
                db.begin(),
                owned_transaction_budget(db, 1000, 2000, 10000),
            ):
                if self.recovery.current(db, self._scope(snapshot), lock=True) != scope:
                    raise DomainError("PROGRESS_PREFIX_CHANGED", "Prepared attempt advanced", 409)
                selected = self.core.removable_groups(db, batch)
                sources = (
                    self.reader.disposed_preparations_in_transaction(
                        db,
                        snapshot,
                        tuple(
                            PreparedMetadata.model_validate(g.primary.event.payload).batch_id
                            for g in selected
                        ),
                        now=utc(self.clock()),
                    )
                    if selected
                    else {}
                )
                approved = []
                for group in selected:
                    data = PreparedMetadata.model_validate(group.primary.event.payload)
                    source = sources.get(data.batch_id)
                    if source is None:
                        continue
                    ref = source.header.source.source
                    parent = group.parents[0].event
                    segment = source.segment
                    if (
                        (data.consumer_id, data.revision, data.first_seq, data.last_seq)
                        == (
                            ref.configuration.consumer_id,
                            ref.revision,
                            ref.before_after_seq + 1,
                            ref.after_seq,
                        )
                        and group.primary.event.recorded_at >= segment.created_at
                        and parent.event_id == segment.event_id
                        and parent.payload.get("fingerprint") == segment.original_fingerprint
                        and parent.payload.get("segment_count") == segment.segment_count
                    ):
                        approved.append(group)
                removed = self.core.expire(db, scope, tuple(approved)) if approved else 0
                if not remaining and key not in self.inventory_more:
                    self.core.complete(db, scope)
                commit_owned_transaction(db)
            more = bool(remaining) or key in self.inventory_more
            if more:
                self.pending[key] = (snapshot, scope, remaining or None)
                self.available[key] = utc(self.clock())
            else:
                self.pending.pop(key)
                self.available.pop(key, None)
                self.inventory_cursor.pop(key, None)
                self.inventory_more.discard(key)
            return {
                "state": "ready" if more else "completed",
                "groups": removed,
                "rows": removed * 3,
            }
        except (DomainError, DBAPIError) as e:
            if isinstance(e, DomainError) and e.code == "PROGRESS_GATE_BUSY":
                self.available[key] = utc(self.clock()) + timedelta(seconds=5)
                return {"state": "waiting", "reason": e.code}
            if isinstance(e, DomainError) and e.code == "PROGRESS_PREFIX_CHANGED":
                self.pending.pop(key, None)
                self.available.pop(key, None)
                self.inventory_cursor.pop(key, None)
                self.inventory_more.discard(key)
                self.scan_epoch = None
                self.discovery_more = True
                return {"state": "superseded"}
            code = e.code if isinstance(e, DomainError) else database_failure(e)
            self.failures[key] = self.failures.get(key, 0) + 1
            try:
                with self.sessions() as db:
                    transaction_budget(db, 1000, 1000, 3000)
                    self.failures[key] = self.core.record_failure(db, scope, code)
                    commit_owned_transaction(db)
            except DBAPIError:
                pass
            if self.failures[key] < 3:
                self.available[key] = utc(self.clock()) + timedelta(seconds=30)
            else:
                self.available.pop(key, None)
            return {"state": "waiting" if self.failures[key] < 3 else "failed", "reason": code}
