"""Short durable leases surround bounded reads; no role call holds a database transaction."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.db_wakeup import notify_database_work
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.notifications.schemas import NoticeContent, NotificationIntent
from aris.core.time import utc
from aris.plugins.host import ReadWorkflowResult
from aris.plugins.manifest import ReadWorkflowManifest, canonical
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_repo import ReadSubscriptionRepository
from aris.plugins.subscription_retention import retire_subscription_history
from aris.plugins.subscription_schemas import (
    EMPTY_AGENDA,
    EMPTY_DIGEST,
    UNCHANGED,
    WAKE_CHANNEL,
    CreateReadSubscription,
    IdleNotice,
    QuotaMilestone,
    QuotaNotice,
    subscription_notice_id,
    subscription_run_id,
)
from aris.plugins.subscription_service import (
    ReadSubscriptionService,
    ReadSubscriptionTemplate,
    result_digest,
)
from aris.plugins.subscription_summary import (
    agenda_summary,
    has_pending_reminders,
    idle_notice,
    quota_milestone,
    same_summary,
    subscription_summary,
)


@dataclass(frozen=True)
class ReadSubscriptionClaim:
    run_id: UUID
    subscription_id: UUID
    owner_id: UUID
    token: UUID
    version: int
    actor: ExternalCommandActor
    request: CreateReadSubscription
    manifest: ReadWorkflowManifest


class ReadSubscriptionRuns:
    """One run per tick. Reclaimed reads may repeat; stable notice identity never does."""

    def __init__(self, service: ReadSubscriptionService) -> None:
        self.service, self.sessions = service, service.sessions

    @staticmethod
    def budget(db: Session) -> None:
        transaction_budget(db, 100, 1000, 5000)

    def repo(self, db: Session) -> ReadSubscriptionRepository:
        return ReadSubscriptionRepository(db, self.service.namespace.namespace)

    def next_due_at(self) -> datetime | None:
        try:
            with self.sessions() as db:
                self.budget(db)
                value = self.repo(db).next_due()
                return utc(value) if value is not None else None
        except DBAPIError:
            raise DomainError(
                "SUBSCRIPTION_UNAVAILABLE", "Query deadline is unavailable", 503
            ) from None

    @staticmethod
    def release(run: ReadSubscriptionRunRow, now: datetime, code: str | None) -> None:
        run.lease_token = run.lease_expires_at = None
        run.version += 1
        run.reason, run.updated_at = code, now

    def record(self, db: Session, parent: ReadSubscriptionRow, run: ReadSubscriptionRunRow) -> None:
        """Keep original finite attempt outcomes without retaining tool bodies."""
        id = str(subscription_notice_id(UUID(run.id))) if run.state == "ready" else str(uuid4())
        action = "plugin.read_subscription." + run.state
        payload = {
            "subscription_id": parent.id,
            "run_id": run.id,
            "state": run.state,
            "attempts": run.attempts,
            "reason": run.reason,
        }
        db.add(
            DomainEvent(
                event_id=id,
                event_type=action,
                event_version=1,
                aggregate_type="read_subscription_run",
                aggregate_id=run.id,
                aggregate_version=run.version,
                occurred_at=run.updated_at,
                recorded_at=run.updated_at,
                actor="system:read-subscription",
                correlation_id="read-subscription-" + run.id,
                causation_id=run.id,
                payload=payload,
            )
        )
        db.flush()
        db.add(OutboxEntry(event_id=id, created_at=run.updated_at))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor="system:read-subscription",
                action=action,
                target=run.id,
                request_id="read-subscription-" + run.id,
                recorded_at=run.updated_at,
                changes=payload,
            )
        )

    def pause(
        self,
        db: Session,
        parent: ReadSubscriptionRow,
        run: ReadSubscriptionRunRow,
        code: str,
        now: datetime,
    ) -> None:
        parent.state, parent.next_due_at, parent.reason = "paused", None, code
        parent.version += 1
        parent.updated_at = now
        self.repo(db).cancel_pending(UUID(parent.id), now)
        run.state = "unavailable"
        self.release(run, now, code)
        self.record(db, parent, run)
        # A previously queued calendar task becomes a no-op at its exact deadline.
        # Cancelling it here would invert Core-job -> owner -> run lock ordering.
        notify_database_work(db, WAKE_CHANNEL, "changed")

    def claim(self) -> ReadSubscriptionClaim | str | None:
        try:
            with self.sessions.begin() as db:
                self.budget(db)
                repo, now = self.repo(db), self.service.now()
                candidate = repo.next_candidate(now)
                if candidate is None:
                    return None
                parent = repo.get(UUID(candidate.subscription_id))
                if parent is None:
                    raise DomainError("SUBSCRIPTION_UNAVAILABLE", "Query owner is unavailable", 503)
                owner = UUID(parent.owner_id)
                repo.lock_owner(owner)
                parent = repo.get(UUID(candidate.subscription_id), lock=True)
                run = repo.run(UUID(candidate.id), lock=True)
                if parent is None or run is None or parent.state not in ("active", "completed"):
                    return "lost_claim"
                due = run.lease_expires_at if run.state == "running" else run.available_at
                if (
                    run.state not in ("pending", "running", "retry")
                    or due is None
                    or utc(due) > now
                ):
                    return "lost_claim"
                self.service.result(run, parent)
                request = self.service.definition(parent)
                if now > utc(run.scheduled_for) + timedelta(days=1):
                    run.state = "skipped"
                    self.release(run, now, "OCCURRENCE_EXPIRED")
                    parent.skipped += 1
                    parent.updated_at = now
                    parent.version += 1
                    self.record(db, parent, run)
                    return "skipped"
                try:
                    actor = self.service.owner(db, owner, "read-subscription-" + run.id)
                    manifest, _ = self.service.sources.prepare(db, owner, request)
                except DomainError as error:
                    if error.status not in (403, 404, 409, 422):
                        raise
                    self.pause(db, parent, run, error.code, now)
                    return "paused"
                if run.attempts >= 3:
                    run.state = "unavailable"
                    self.release(run, now, "READ_ATTEMPTS_EXHAUSTED")
                    self.record(db, parent, run)
                    return "unavailable"
                if run.state == "running":
                    self.release(run, now, "READ_LEASE_EXPIRED")
                    run.state = "retry"
                    self.record(db, parent, run)
                token = uuid4()
                run.state, run.lease_token = "running", str(token)
                run.lease_expires_at = now + timedelta(seconds=30)
                run.version += 1
                run.attempts += 1
                run.reason, run.updated_at = None, now
                return ReadSubscriptionClaim(
                    UUID(run.id),
                    UUID(parent.id),
                    owner,
                    token,
                    run.version,
                    actor,
                    request,
                    manifest,
                )
        except DBAPIError:
            raise DomainError(
                "SUBSCRIPTION_UNAVAILABLE", "Query claim is unavailable", 503
            ) from None

    def current(
        self, db: Session, claim: ReadSubscriptionClaim, *, lock: bool = False
    ) -> tuple[ReadSubscriptionRow, ReadSubscriptionRunRow]:
        repo = self.repo(db)
        if lock:
            repo.lock_owner(claim.owner_id)
        parent = repo.get(claim.subscription_id, lock=lock)
        run = repo.run(claim.run_id, lock=lock)
        if (
            parent is None
            or run is None
            or parent.owner_id != str(claim.owner_id)
            or parent.state not in ("active", "completed")
            or run.state != "running"
            or run.subscription_id != str(claim.subscription_id)
            or run.lease_token != str(claim.token)
            or run.version != claim.version
            or run.lease_expires_at is None
            or utc(run.lease_expires_at) <= self.service.now()
        ):
            raise DomainError("READ_CLAIM_LOST", "Scheduled query was stopped or reclaimed", 409)
        if self.service.definition(parent) != claim.request:
            raise DomainError("READ_CLAIM_LOST", "Scheduled query definition changed", 409)
        self.service.result(run, parent)
        return parent, run

    def guard(self, claim: ReadSubscriptionClaim) -> None:
        try:
            with self.sessions() as db:
                self.budget(db)
                self.current(db, claim)
                self.service.owner(db, claim.owner_id, claim.actor.request_id)
                self.service.sources.prepare(db, claim.owner_id, claim.request)
        except DBAPIError:
            raise DomainError(
                "SUBSCRIPTION_UNAVAILABLE", "Query check is unavailable", 503
            ) from None

    def unchanged(
        self,
        db: Session,
        claim: ReadSubscriptionClaim,
        parent: ReadSubscriptionRow,
        run: ReadSubscriptionRunRow,
        content: NoticeContent,
    ) -> bool:
        """Only the adjacent slot of this locked plan can suppress a new notice."""
        if claim.request.notify != "on_change" or run.ordinal == 0:
            return False
        previous = self.repo(db).run(subscription_run_id(claim.subscription_id, run.ordinal - 1))
        if previous is None or previous.state != "ready":
            return False
        saved = self.service.result(previous, parent)
        if saved.content is None or not same_summary(saved.content, content):
            return False
        if saved.reason == UNCHANGED:
            return True
        event = subscription_notice_id(saved.run_id)
        states = self.service.notifications.delivery_states_in_transaction(
            db, (event,), claim.owner_id
        )
        # Only a definite failure warrants another notice for an equal new observation.
        # An uncertain outcome must never be treated as evidence that delivery failed.
        return states.get(event) != "failed"

    def quota_silence_reason(
        self,
        db: Session,
        claim: ReadSubscriptionClaim,
        parent: ReadSubscriptionRow,
        marker: QuotaMilestone,
    ) -> str | None:
        if marker.level == "unknown":
            return "QUOTA_UNAVAILABLE"
        if marker.level == "below":
            return "QUOTA_BELOW"
        events = []
        for row in self.repo(db).recent_quota_notices(claim.owner_id, claim.subscription_id):
            previous = self.service.result(row, parent)
            prior = previous.milestone
            if (
                prior
                and prior.week_start == marker.week_start
                and (prior.level == "100" or prior.level == marker.level)
            ):
                events.append(subscription_notice_id(previous.run_id))
        if not events:
            return None
        states = self.service.notifications.delivery_states_in_transaction(
            db, tuple(events), claim.owner_id
        )
        # Pending and ambiguous outcomes must never be mistaken for failed delivery.
        if any(states.get(event) != "failed" for event in events):
            return "QUOTA_ALREADY_NOTIFIED"
        return None

    def finish(
        self,
        claim: ReadSubscriptionClaim,
        content: NoticeContent | None,
        code: str | None = None,
        *,
        pause: bool = False,
        milestone: QuotaMilestone | None = None,
        pending: bool | None = None,
        idle: IdleNotice | None = None,
    ) -> str:
        try:
            with self.sessions.begin() as db:
                self.budget(db)
                try:
                    parent, run = self.current(db, claim, lock=True)
                except DomainError as error:
                    if error.code == "READ_CLAIM_LOST":
                        return "lost_claim"
                    raise
                now = self.service.now()
                try:
                    self.service.owner(db, claim.owner_id, claim.actor.request_id)
                    self.service.sources.prepare(db, claim.owner_id, claim.request)
                except DomainError as error:
                    if error.status not in (403, 404, 409, 422):
                        raise
                    code, pause = error.code, True
                if pause:
                    self.pause(db, parent, run, code or "READ_ACCESS_CHANGED", now)
                    return "paused"
                if content is None:
                    self.release(run, now, code)
                    if run.attempts < 3 and now < utc(run.scheduled_for) + timedelta(days=1):
                        run.state = "retry"
                        run.available_at = now + timedelta(seconds=30 * run.attempts)
                    else:
                        run.state = "unavailable"
                    self.record(db, parent, run)
                else:
                    if now > utc(run.scheduled_for) + timedelta(days=1):
                        run.state = "skipped"
                        self.release(run, now, "OCCURRENCE_EXPIRED")
                        parent.skipped += 1
                        parent.version += 1
                        parent.updated_at = now
                        self.record(db, parent, run)
                        return "skipped"
                    saved: QuotaNotice | IdleNotice | NoticeContent
                    if claim.request.notify == "if_idle":
                        if (
                            idle is None
                            or idle.node_id != claim.request.parameters["node_id"]
                            or idle.content != content
                        ):
                            raise DomainError("TOOL_OUTPUT_INVALID", "GPU status required", 503)
                        reason = idle.silence_reason
                        saved = idle
                    elif claim.request.notify in ("if_pending", "if_upcoming"):
                        if pending is None:
                            raise DomainError("TOOL_OUTPUT_INVALID", "Pending status required", 503)
                        empty = (
                            EMPTY_AGENDA if claim.request.notify == "if_upcoming" else EMPTY_DIGEST
                        )
                        reason = None if pending else empty
                        saved = content
                    elif claim.request.notify == "quota_milestones":
                        if milestone is None:
                            raise DomainError("TOOL_OUTPUT_INVALID", "Quota decision required", 503)
                        reason = self.quota_silence_reason(db, claim, parent, milestone)
                        saved = QuotaNotice(content=content, milestone=milestone)
                    else:
                        reason = (
                            UNCHANGED if self.unchanged(db, claim, parent, run, content) else None
                        )
                        saved = content
                    self.release(run, now, reason)
                    run.state, run.read_at = "ready", now
                    run.canonical_result = canonical(saved.model_dump(mode="json"))
                    run.result_fingerprint = result_digest(content, run.reason, milestone, idle)
                    # Ready occurrences each own a durable event, including silent results.
                    run.notice_event_id = str(subscription_notice_id(claim.run_id))
                    self.record(db, parent, run)
                    if reason is None:
                        self.service.notifications.enqueue(
                            db,
                            NotificationIntent(
                                event_id=UUID(run.notice_event_id),
                                recipient_user_id=claim.owner_id,
                                template_id=ReadSubscriptionTemplate.definition.template_id,
                                parameters={"content": content.model_dump(mode="json")},
                                request_id=claim.actor.request_id,
                            ),
                        )
                notify_database_work(db, WAKE_CHANNEL, "changed")
                db.flush()
                if run.state in ("ready", "unavailable"):
                    retire_subscription_history(db, parent, self.service, now)
                return run.state
        except DBAPIError:
            raise DomainError(
                "SUBSCRIPTION_UNAVAILABLE", "Query result is unavailable", 503
            ) from None

    def run_once(self, cancelled: Event | None = None) -> str | None:
        claim = self.claim()
        if claim is None:
            return self.reconcile_calendar()
        if not isinstance(claim, ReadSubscriptionClaim):
            return claim
        try:
            result: ReadWorkflowResult = self.service.sources.host(claim.manifest).execute(
                claim.actor,
                claim.request.workflow,
                cancelled=cancelled,
                current_guard=lambda: self.guard(claim),
            )
            if any(task.state in ("access_denied", "not_enabled") for task in result.tasks):
                return self.finish(claim, None, "READ_ACCESS_CHANGED", pause=True)
            if cancelled is not None and cancelled.is_set():
                return self.finish(claim, None, "READ_INTERRUPTED")
            if result.state == "unavailable":
                return self.finish(claim, None, "READ_DEPENDENCY_UNAVAILABLE")
            pending = None
            if claim.manifest.plugin_id == "plugin.aris.own_agenda":
                content, pending = agenda_summary(
                    claim.manifest.name, result, claim.request.repeat.timezone
                )
            else:
                content = subscription_summary(
                    claim.manifest.name, result, self.service.now(), claim.request.repeat.timezone
                )
            milestone = None
            idle = None
            if claim.request.notify == "if_idle":
                idle = idle_notice(result, claim.request.parameters["node_id"], content)
                content = idle.content
            elif claim.request.notify == "if_pending":
                pending = has_pending_reminders(result)
            elif claim.request.notify == "quota_milestones":
                milestone = quota_milestone(
                    result, claim.owner_id, claim.request.parameters["node_id"]
                )
                if milestone.level in ("80", "100"):
                    content = content.model_copy(
                        update={"title": f"本周已核实使用达额度的 {milestone.level}%"}
                    )
        except DomainError as error:
            return self.finish(claim, None, error.code, pause=error.status in (403, 404, 409, 422))
        return self.finish(claim, content, milestone=milestone, pending=pending, idle=idle)

    def reconcile_calendar(self) -> str | None:
        """Reflect a Core refusal without bypassing or retrying its authorization decision."""
        try:
            with self.sessions() as db:
                self.budget(db)
                parent = self.repo(db).due_calendar(self.service.now())
                if parent is None:
                    return None
                self.service.definition(parent)
                task = self.service.task(parent)
            stored = self.service._scheduler().exact(task.id)
            if stored.request != task or stored.state not in ("blocked", "dead"):
                return None
            with self.sessions.begin() as db:
                self.budget(db)
                repo = self.repo(db)
                repo.lock_owner(task.owner_id)
                parent = repo.get(UUID(str(task.payload["subscription_id"])), lock=True)
                if parent is None or parent.state != "active" or self.service.task(parent) != task:
                    return "lost_claim"
                now = self.service.now()
                parent.state, parent.next_due_at = "paused", None
                parent.reason = stored.error_code or "READ_CALENDAR_BLOCKED"
                parent.version += 1
                parent.updated_at = now
                repo.cancel_pending(UUID(parent.id), now)
                self.service.event(
                    db,
                    parent,
                    "plugin.read_subscription.paused",
                    "read-subscription-" + parent.id,
                    "system:read-subscription",
                )
                notify_database_work(db, WAKE_CHANNEL, "changed")
                return "paused"
        except DBAPIError:
            raise DomainError(
                "SUBSCRIPTION_UNAVAILABLE", "Query calendar is unavailable", 503
            ) from None
