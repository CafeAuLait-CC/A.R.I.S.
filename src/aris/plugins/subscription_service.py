"""Confirmed owner schedules; short transactions never execute role queries or transports."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from pydantic import JsonValue, ValidationError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope, ExternalUserLookup
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.db_wakeup import notify_database_work
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.notifications.schemas import NoticeContent, NotificationTemplateDefinition
from aris.core.notifications.service import NotificationService, NotificationTemplate
from aris.core.scheduler.schemas import ScheduledTask, SchedulerContext
from aris.core.scheduler.service import SchedulerService
from aris.core.time import utc
from aris.modules.reminders.recurrence import final_ordinal, next_occurrence
from aris.plugins.manifest import canonical
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from aris.plugins.subscription_repo import ReadSubscriptionRepository
from aris.plugins.subscription_retention import retire_subscription_history
from aris.plugins.subscription_schemas import (
    EMPTY_AGENDA,
    EMPTY_DIGEST,
    GPU_SILENT,
    PERMISSION,
    QUOTA_SILENT,
    SILENT_RESULTS,
    UNCHANGED,
    WAKE_CHANNEL,
    CreateReadSubscription,
    IdleNotice,
    QuotaMilestone,
    QuotaNotice,
    RescheduleReadSubscription,
    RunState,
    StopReadSubscription,
    SubscriptionDraft,
    SubscriptionPage,
    SubscriptionPreview,
    SubscriptionQuery,
    SubscriptionRescheduleDraft,
    SubscriptionReschedulePreview,
    SubscriptionRescheduleResult,
    SubscriptionResult,
    SubscriptionResultsPage,
    SubscriptionResultsQuery,
    SubscriptionState,
    SubscriptionView,
    subscription_notice_id,
    subscription_run_id,
)
from aris.plugins.subscription_sources import SubscriptionSources

GLOBAL = AccessScope(type="global", id="*")


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def result_digest(
    content: NoticeContent,
    reason: str | None,
    milestone: QuotaMilestone | None = None,
    idle: IdleNotice | None = None,
) -> str:
    if idle is not None:
        return digest({"gpu": idle.model_dump(mode="json"), "reason": reason})
    values = content.model_dump(mode="json")
    if milestone is not None:
        return digest(
            {"content": values, "milestone": milestone.model_dump(mode="json"), "reason": reason}
        )
    # Bind an intentional no-send decision without rewriting existing delivery evidence.
    return digest(
        {"content": values, "reason": reason}
        if reason in (UNCHANGED, EMPTY_DIGEST, EMPTY_AGENDA)
        else values
    )


def unavailable() -> DomainError:
    return DomainError("SUBSCRIPTION_UNAVAILABLE", "Saved scheduled query is unavailable", 503)


class ReadSubscriptionTemplate(NotificationTemplate):
    definition = NotificationTemplateDefinition(
        template_id="plugin.read_subscription", revision="1"
    )

    def render(self, parameters: dict[str, JsonValue]) -> NoticeContent:
        if set(parameters) != {"content"}:
            raise ValueError("Subscription notice requires one bounded presentation snapshot")
        return NoticeContent.model_validate(parameters["content"])


class ReadSubscriptionService:
    def __init__(self, sources: SubscriptionSources, allowed_users: tuple[str, ...]) -> None:
        registry = sources.registry
        if (
            registry.namespace.provider != "slack"
            or not allowed_users
            or len(allowed_users) > 64
            or len(set(allowed_users)) != len(allowed_users)
        ):
            raise ValueError("Read subscriptions require an explicit own-recipient scope")
        self.sources, self.sessions, self.namespace = sources, registry.sessions, registry.namespace
        self.access, self.clock = registry.access, registry.clock
        self.allowed_users = frozenset(allowed_users)
        self.kind = (
            "plugin.read_subscription."
            + hashlib.sha256(
                (self.namespace.provider + "/" + self.namespace.namespace).encode()
            ).hexdigest()[:16]
        )
        self.scheduler: SchedulerService | None = None
        self.notifications = NotificationService(
            self.sessions,
            self.namespace,
            (ReadSubscriptionTemplate(),),
            clock=self.clock,
            delivery_guard=self.delivery_guard,
        )

    def now(self) -> datetime:
        value = self.clock()
        if value.utcoffset() is None:
            raise ValueError("Subscription clock requires timezone")
        return value.astimezone(UTC)

    def owner(self, db: Session, id: UUID, request_id: str) -> ExternalCommandActor:
        target = self.access.external_target_in_transaction(
            db,
            ExternalUserLookup(
                provider=self.namespace.provider, namespace=self.namespace.namespace, user_id=id
            ),
        )
        if target is None or target.subject.external_id not in self.allowed_users:
            raise DomainError("PERMISSION_DENIED", "Scheduled queries are unavailable", 403)
        self.access.require_in_transaction(
            db, AccessRequest(user_id=id, permission=PERMISSION, scope=GLOBAL)
        )
        return ExternalCommandActor(subject=target.subject, request_id=request_id)

    def actor(self, db: Session, actor: ExternalCommandActor) -> UUID:
        id = self.sources.registry.actor(db, actor)
        current = self.owner(db, id, actor.request_id)
        if current.subject != actor.subject:
            raise DomainError("PERMISSION_DENIED", "Scheduled query owner changed", 403)
        return id

    def fingerprint(self, request: CreateReadSubscription, owner: UUID) -> str:
        return digest(
            {
                "owner_id": str(owner),
                "namespace": self.namespace.model_dump(mode="json"),
                "request": request.model_dump(mode="json"),
            }
        )

    def definition(self, row: ReadSubscriptionRow) -> CreateReadSubscription:
        try:
            if (
                len(row.canonical_request.encode()) > 32768
                or row.namespace != self.namespace.namespace
            ):
                raise ValueError("Different subscription scope or size")
            request = CreateReadSubscription.model_validate_json(row.canonical_request)
            if (
                canonical(request.model_dump(mode="json")) != row.canonical_request
                or str(request.id) != row.id
                or request.first_at != utc(row.first_at)
                or self.fingerprint(request, UUID(row.owner_id)) != row.fingerprint
            ):
                raise ValueError("Subscription content differs")
            if row.state == "active":
                if row.next_due_at is None:
                    raise ValueError("Subscription calendar is missing")
                due = utc(row.next_due_at)
                expected = next_occurrence(
                    request.first_at, request.repeat, due - timedelta(microseconds=1)
                )
                if (
                    expected is None
                    or expected.due_at != due
                    or expected.ordinal != row.next_ordinal
                ):
                    raise ValueError("Subscription calendar differs")
            return request
        except (ValueError, TypeError, RecursionError):
            raise unavailable() from None

    def result(
        self, row: ReadSubscriptionRunRow, parent: ReadSubscriptionRow
    ) -> SubscriptionResult:
        try:
            request = self.definition(parent)
            expected = next_occurrence(
                request.first_at, request.repeat, utc(row.scheduled_for) - timedelta(microseconds=1)
            )
            if (
                row.subscription_id != parent.id
                or row.definition_fingerprint != parent.fingerprint
                or row.id != str(subscription_run_id(UUID(parent.id), row.ordinal))
                or utc(row.scheduled_for) < utc(parent.first_at)
                or expected is None
                or expected.due_at != utc(row.scheduled_for)
                or expected.ordinal != row.ordinal
            ):
                raise ValueError("Subscription execution differs")
            content = None
            milestone = None
            idle = None
            if row.canonical_result is not None:
                if len(row.canonical_result.encode()) > 16384:
                    raise ValueError("Oversized subscription result")
                saved: NoticeContent | QuotaNotice | IdleNotice
                if request.notify == "if_idle":
                    saved = idle = IdleNotice.model_validate_json(row.canonical_result)
                    if (
                        idle.node_id != request.parameters["node_id"]
                        or row.reason != idle.silence_reason
                    ):
                        raise ValueError("Invalid GPU notification decision")
                    content = idle.content
                elif request.notify == "quota_milestones":
                    saved = QuotaNotice.model_validate_json(row.canonical_result)
                    content, milestone = saved.content, saved.milestone
                    expected_reason = {"below": "QUOTA_BELOW", "unknown": "QUOTA_UNAVAILABLE"}.get(
                        milestone.level
                    )
                    if (
                        (milestone.week_start is None) != (milestone.level == "unknown")
                        or (expected_reason is not None and row.reason != expected_reason)
                        or (
                            expected_reason is None
                            and row.reason not in (None, "QUOTA_ALREADY_NOTIFIED")
                        )
                    ):
                        raise ValueError("Invalid quota notification decision")
                else:
                    saved = content = NoticeContent.model_validate_json(row.canonical_result)
                if (
                    canonical(saved.model_dump(mode="json")) != row.canonical_result
                    or result_digest(content, row.reason, milestone, idle) != row.result_fingerprint
                ):
                    raise ValueError("Subscription result fingerprint differs")
            if row.reason in GPU_SILENT and (idle is None or row.state != "ready"):
                raise ValueError("Invalid silent GPU result")
            if row.reason in QUOTA_SILENT and (milestone is None or row.state != "ready"):
                raise ValueError("Invalid silent quota result")
            if row.reason == EMPTY_AGENDA and (
                request.notify != "if_upcoming" or row.state != "ready"
            ):
                raise ValueError("Invalid empty agenda result")
            if row.reason == EMPTY_DIGEST and (
                request.notify != "if_pending" or row.state != "ready"
            ):
                raise ValueError("Invalid empty reminder result")
            if row.reason == UNCHANGED and (
                request.notify != "on_change" or row.state != "ready" or row.ordinal == 0
            ):
                raise ValueError("Invalid unchanged result")
            if row.state == "ready" and (
                content is None
                or row.read_at is None
                or row.notice_event_id != str(subscription_notice_id(UUID(row.id)))
            ):
                raise ValueError("Completed subscription execution has no notice")
            return SubscriptionResult(
                milestone=milestone,
                run_id=UUID(row.id),
                scheduled_for=utc(row.scheduled_for),
                read_at=utc(row.read_at) if row.read_at else None,
                state=cast(RunState, row.state),
                reason=row.reason,
                content=content,
            )
        except (ValueError, TypeError, RecursionError):
            raise unavailable() from None

    def view(
        self,
        db: Session,
        row: ReadSubscriptionRow,
        *,
        saved_runs: dict[str, ReadSubscriptionRunRow] | None = None,
        delivery_states: dict[UUID, str] | None = None,
        validations: dict[str, bool] | None = None,
    ) -> SubscriptionView:
        request = self.definition(row)
        result = None
        if row.last_run_id:
            saved = (
                saved_runs.get(row.last_run_id)
                if saved_runs is not None
                else ReadSubscriptionRepository(db, self.namespace.namespace).run(
                    UUID(row.last_run_id)
                )
            )
            if saved is None:
                raise unavailable()
            result = self.result(saved, row)
            key = digest(
                {"source": request.source.model_dump(mode="json"), "parameters": request.parameters}
            )
            valid = validations.get(key) if validations is not None else None
            if valid is None:
                try:
                    self.sources.prepare(db, UUID(row.owner_id), request)
                    valid = True
                except DomainError as error:
                    if error.status not in (403, 404, 409, 422):
                        raise
                    valid = False
                if validations is not None:
                    validations[key] = valid
            if not valid:
                result = result.model_copy(
                    update={"content": None, "reason": "READ_ACCESS_CHANGED"}
                )
            if saved.notice_event_id:
                states = (
                    delivery_states
                    if delivery_states is not None
                    else self.notifications.delivery_states_in_transaction(
                        db, (UUID(saved.notice_event_id),), UUID(row.owner_id)
                    )
                )
                result = result.model_copy(
                    update={"delivery_state": states.get(UUID(saved.notice_event_id))}
                )
        return SubscriptionView(
            id=request.id,
            source=request.source,
            name=row.name,
            parameters=request.parameters,
            notify=request.notify,
            first_at=request.first_at,
            repeat=request.repeat,
            state=cast(SubscriptionState, row.state),
            version=row.version,
            next_due_at=utc(row.next_due_at) if row.next_due_at else None,
            skipped=row.skipped,
            reason=row.reason,
            last_result=result,
            created_at=utc(row.created_at),
            updated_at=utc(row.updated_at),
        )

    def read(self, actor: ExternalCommandActor, query: SubscriptionQuery) -> SubscriptionPage:
        with self.sessions() as db:
            transaction_budget(db, 100, 1000, 6000)
            owner = self.actor(db, actor)
            repo = ReadSubscriptionRepository(db, self.namespace.namespace)
            rows = repo.list(owner, query)
            visible = rows[: query.limit]
            runs = repo.runs(
                tuple(UUID(row.last_run_id) for row in visible if row.last_run_id), owner
            )
            states = self.notifications.delivery_states_in_transaction(
                db,
                tuple(UUID(run.notice_event_id) for run in runs.values() if run.notice_event_id),
                owner,
            )
            validations: dict[str, bool] = {}
            views = tuple(
                self.view(db, row, saved_runs=runs, delivery_states=states, validations=validations)
                for row in visible
            )
            changes = self.sources.changes(db, tuple(view.source for view in views))
            result = SubscriptionPage(
                subscriptions=tuple(
                    view.model_copy(
                        update={"source_issue" if isinstance(change, str) else "upgrade": change}
                    )
                    if change is not None
                    else view
                    for view, change in zip(views, changes, strict=True)
                ),
                next_before=UUID(rows[query.limit - 1].id) if len(rows) > query.limit else None,
            )
            if self.actor(db, actor) != owner:
                raise DomainError("PERMISSION_DENIED", "Scheduled query owner changed", 403)
            return result

    def preview(self, actor: ExternalCommandActor, draft: SubscriptionDraft) -> SubscriptionPreview:
        with self.sessions() as db:
            transaction_budget(db, 100, 1000, 4000)
            owner = self.actor(db, actor)
            _, source = self.sources.current(db, draft.workflow)
            try:
                request = CreateReadSubscription.model_validate(
                    {
                        "id": str(draft.id),
                        "source": source.model_dump(mode="json"),
                        "parameters": draft.workflow.parameters,
                        "notify": draft.notify,
                        "first_at": draft.first_at,
                        "repeat": draft.repeat,
                    }
                )
            except ValidationError:
                raise DomainError(
                    "SUBSCRIPTION_INPUT_INVALID", "Check query parameters and calendar", 422
                ) from None
            self._time(request)
            manifest, _ = self.sources.prepare(db, owner, request)
            self.actor(db, actor)
            return SubscriptionPreview(
                request=request, name=manifest.name, capabilities=manifest.permissions
            )

    def read_results(
        self, actor: ExternalCommandActor, query: SubscriptionResultsQuery
    ) -> SubscriptionResultsPage:
        with self.sessions() as db:
            transaction_budget(db, 100, 1000, 6000)
            owner = self.actor(db, actor)
            repo = ReadSubscriptionRepository(db, self.namespace.namespace)
            parent = repo.get(query.id)
            if parent is None or parent.owner_id != str(owner):
                raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
            definition = self.definition(parent)
            name, fingerprint = parent.name, parent.fingerprint

            def allowed() -> bool:
                try:
                    self.sources.prepare(db, owner, definition)
                    return True
                except DomainError as error:
                    if error.status not in (403, 404, 409, 422):
                        raise
                    return False

            valid = allowed()
            rows = repo.history(owner, query)
            visible = rows[: query.limit]
            next_before = visible[-1].ordinal if len(rows) > query.limit else None
            results = tuple(self.result(row, parent) for row in visible)
            states = self.notifications.delivery_states_in_transaction(
                db,
                tuple(UUID(row.notice_event_id) for row in visible if row.notice_event_id),
                owner,
            )
            # READ COMMITTED plus fresh ORM values observes revocation/source changes
            # committed during this bounded read; no role query or transport runs here.
            db.expire_all()
            if self.actor(db, actor) != owner:
                raise DomainError("PERMISSION_DENIED", "Scheduled query owner changed", 403)
            current = repo.get(query.id)
            if current is None or current.owner_id != str(owner):
                raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
            if current.fingerprint != fingerprint or self.definition(current) != definition:
                raise unavailable()
            valid = allowed() and valid
            return SubscriptionResultsPage(
                subscription_id=query.id,
                name=name,
                timezone=definition.repeat.timezone,
                results=tuple(
                    result.model_copy(
                        update={
                            "delivery_state": states.get(subscription_notice_id(result.run_id)),
                            **(
                                {"content": None, "reason": "READ_ACCESS_CHANGED"}
                                if not valid
                                else {}
                            ),
                        }
                    )
                    for result in results
                ),
                next_before_ordinal=next_before,
                read_at=self.now(),
            )

    def _time(self, request: CreateReadSubscription) -> None:
        now = self.now()
        if not now + timedelta(minutes=1) <= request.first_at <= now + timedelta(days=366):
            raise DomainError(
                "SUBSCRIPTION_TIME_INVALID", "Choose a time one minute to 366 days ahead", 422
            )

    def preview_reschedule(
        self, actor: ExternalCommandActor, draft: SubscriptionRescheduleDraft
    ) -> SubscriptionReschedulePreview:
        with self.sessions() as db:
            transaction_budget(db, 100, 1000, 5000)
            owner = self.actor(db, actor)
            row = ReadSubscriptionRepository(db, self.namespace.namespace).get(draft.previous.id)
            if row is None or row.owner_id != str(owner):
                raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
            if row.version != draft.previous.expected_version:
                raise DomainError("CONFLICT", "Scheduled query changed; reload before editing", 409)
            original = self.definition(row)
            if draft.repeat.timezone != original.repeat.timezone:
                raise DomainError(
                    "CONFLICT", "Rescheduling must retain the original calendar timezone", 409
                )
            if draft.upgrade is not None:
                self.sources.require_upgrade(db, original.source, draft.upgrade)
            try:
                replacement = CreateReadSubscription(
                    id=draft.replacement_id,
                    source=draft.upgrade.source if draft.upgrade else original.source,
                    parameters=original.parameters,
                    notify=draft.notify if draft.notify is not None else original.notify,
                    first_at=draft.first_at,
                    repeat=draft.repeat,
                )
                request = RescheduleReadSubscription(
                    previous=draft.previous, replacement=replacement, upgrade=draft.upgrade
                )
            except ValidationError:
                raise DomainError(
                    "SUBSCRIPTION_INPUT_INVALID", "Check the revised query calendar", 422
                ) from None
            self._time(replacement)
            self.sources.prepare(db, owner, replacement)
            result = SubscriptionReschedulePreview(
                request=request,
                previous=self.view(db, row),
            )
            self.actor(db, actor)
            return result

    def _scheduler(self) -> SchedulerService:
        if self.scheduler is None:
            raise DomainError(
                "SUBSCRIPTION_NOT_CONFIGURED", "Scheduled queries are unavailable", 503
            )
        return self.scheduler

    def task(self, row: ReadSubscriptionRow) -> ScheduledTask:
        if row.next_due_at is None:
            raise ValueError("An active subscription requires its next deadline")
        return ScheduledTask(
            key=f"read-subscription/{row.id}/{row.next_ordinal}",
            kind=self.kind,
            owner_id=UUID(row.owner_id),
            scope=GLOBAL,
            scheduled_for=utc(row.next_due_at),
            payload={"subscription_id": row.id, "ordinal": row.next_ordinal},
        )

    def create_in_transaction(
        self, db: Session, execution: CommandExecution, request: CreateReadSubscription
    ) -> SubscriptionView:
        self.owner(db, execution.actor_id, execution.request_id)
        if execution.scope != GLOBAL:
            raise DomainError("PERMISSION_DENIED", "Subscription command scope differs", 403)
        request = CreateReadSubscription.model_validate(request.model_dump(mode="json"))
        repo = ReadSubscriptionRepository(db, self.namespace.namespace)
        repo.lock_owner(execution.actor_id)
        old = repo.get(request.id, lock=True)
        if old is not None:
            if old.owner_id != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
            if (
                old.fingerprint != self.fingerprint(request, execution.actor_id)
                or old.state != "active"
            ):
                raise DomainError("CONFLICT", "Subscription ID has different content or state", 409)
            return self.view(db, old)
        self._time(request)
        if repo.active_count(execution.actor_id) >= 20:
            raise DomainError(
                "SUBSCRIPTION_LIMIT", "You already have twenty active scheduled queries", 409
            )
        manifest, _ = self.sources.prepare(db, execution.actor_id, request, lock=True)
        now = self.now()
        row = ReadSubscriptionRow(
            id=str(request.id),
            namespace=self.namespace.namespace,
            owner_id=str(execution.actor_id),
            command_id=str(execution.command_id),
            name=manifest.name,
            canonical_request=canonical(request.model_dump(mode="json")),
            fingerprint=self.fingerprint(request, execution.actor_id),
            first_at=request.first_at,
            next_due_at=request.first_at,
            next_ordinal=0,
            skipped=0,
            state="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
        self._scheduler().enqueue_in_transaction(
            db, SchedulerContext(request_id=execution.request_id), self.task(row)
        )
        self.event(
            db,
            row,
            "plugin.read_subscription.created",
            execution.request_id,
            str(execution.actor_id),
        )
        notify_database_work(db, WAKE_CHANNEL, "changed")
        return self.view(db, row)

    def stop_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        request: StopReadSubscription,
        *,
        strict_version: bool = False,
    ) -> SubscriptionView:
        self.owner(db, execution.actor_id, execution.request_id)
        if execution.scope != GLOBAL:
            raise DomainError("PERMISSION_DENIED", "Subscription command scope differs", 403)
        repo = ReadSubscriptionRepository(db, self.namespace.namespace)
        before = repo.get(request.id)
        if before is None or before.owner_id != str(execution.actor_id):
            raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
        if before.state == "active":
            self._scheduler().cancel_in_transaction(
                db,
                SchedulerContext(request_id=execution.request_id),
                self.task(before).id,
                execution.actor_id,
            )
        repo.lock_owner(execution.actor_id)
        row = repo.get(request.id, lock=True)
        if row is None or row.owner_id != str(execution.actor_id):
            raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
        if strict_version and row.version != request.expected_version:
            raise DomainError("CONFLICT", "Scheduled query changed; reload before editing", 409)
        # Rescheduling consumes even a stopped plan's version, so concurrent
        # confirmations cannot both create replacements from the same old view.
        if row.state == "stopped" and not strict_version:
            return self.view(db, row)
        if row.version != request.expected_version:
            raise DomainError("CONFLICT", "Scheduled query changed; reload before stopping", 409)
        now = self.now()
        row.state = "stopped"
        row.version += 1
        row.next_due_at = None
        row.reason = None
        row.updated_at = now
        repo.cancel_pending(request.id, now)
        self.event(
            db,
            row,
            "plugin.read_subscription.stopped",
            execution.request_id,
            str(execution.actor_id),
        )
        notify_database_work(db, WAKE_CHANNEL, "changed")
        db.flush()
        return self.view(db, row)

    def reschedule_in_transaction(
        self, db: Session, execution: CommandExecution, request: RescheduleReadSubscription
    ) -> SubscriptionRescheduleResult:
        request = RescheduleReadSubscription.model_validate(request.model_dump(mode="json"))
        self.owner(db, execution.actor_id, execution.request_id)
        if execution.scope != GLOBAL:
            raise DomainError("PERMISSION_DENIED", "Subscription command scope differs", 403)
        repo = ReadSubscriptionRepository(db, self.namespace.namespace)
        row = repo.get(request.previous.id)
        if row is None or row.owner_id != str(execution.actor_id):
            raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
        original = self.definition(row)
        if (
            request.replacement.source
            != (request.upgrade.source if request.upgrade else original.source)
            or request.replacement.parameters != original.parameters
            or request.replacement.repeat.timezone != original.repeat.timezone
        ):
            raise DomainError("CONFLICT", "Rescheduling cannot change the saved query", 409)
        previous = self.stop_in_transaction(db, execution, request.previous, strict_version=True)
        if request.upgrade is not None:
            self.sources.require_upgrade(db, original.source, request.upgrade)
        if repo.get(request.replacement.id, lock=True) is not None:
            raise DomainError("CONFLICT", "Rescheduling requires a new subscription ID", 409)
        replacement = self.create_in_transaction(db, execution, request.replacement)
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action="plugin.read_subscription.rescheduled",
                target=str(replacement.id),
                request_id=execution.request_id,
                recorded_at=self.now(),
                changes={
                    "previous_id": str(previous.id),
                    "previous_version": request.previous.expected_version,
                    **(
                        {
                            "from_revision": original.source.revision,
                            "to_revision": request.upgrade.source.revision,
                        }
                        if request.upgrade
                        else {}
                    ),
                    "replacement_id": str(replacement.id),
                    "replacement_fingerprint": self.fingerprint(
                        request.replacement, execution.actor_id
                    ),
                },
            )
        )
        db.flush()
        return SubscriptionRescheduleResult(previous=previous, replacement=replacement)

    def validate(self, request: ScheduledTask) -> None:
        if (
            request.kind != self.kind
            or request.scope != GLOBAL
            or set(request.payload) != {"subscription_id", "ordinal"}
        ):
            raise ValueError("Scheduled read task differs")
        id = UUID(str(request.payload["subscription_id"]))
        ordinal = request.payload["ordinal"]
        if (
            type(ordinal) is not int
            or ordinal < 0
            or request.key != f"read-subscription/{id}/{ordinal}"
        ):
            raise ValueError("Scheduled read occurrence differs")

    def execute_in_transaction(
        self, db: Session, request: ScheduledTask, deadline: float
    ) -> dict[str, JsonValue]:
        self.validate(request)
        repo = ReadSubscriptionRepository(db, self.namespace.namespace)
        repo.lock_owner(request.owner_id)
        row = repo.get(UUID(str(request.payload["subscription_id"])), lock=True)
        if row is None or row.owner_id != str(request.owner_id):
            raise DomainError("NOT_FOUND", "Scheduled query was not found", 404)
        definition = self.definition(row)
        if row.state != "active":
            return {"state": row.state}
        if self.task(row) != request:
            raise DomainError("CONFLICT", "Scheduled read occurrence changed", 409)
        self.owner(db, request.owner_id, "scheduled-read-" + str(request.id))
        now = self.now()
        if now < request.scheduled_for:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Scheduled query is not due", 503)
        id = subscription_run_id(definition.id, row.next_ordinal)
        if repo.run(id) is not None:
            raise DomainError("CONFLICT", "Scheduled read occurrence already exists", 409)
        skipped = now > request.scheduled_for + timedelta(days=1)
        run = ReadSubscriptionRunRow(
            id=str(id),
            subscription_id=row.id,
            ordinal=row.next_ordinal,
            definition_fingerprint=row.fingerprint,
            scheduled_for=request.scheduled_for,
            state="skipped" if skipped else "pending",
            version=1,
            attempts=0,
            available_at=now,
            reason="OCCURRENCE_EXPIRED" if skipped else None,
            created_at=now,
            updated_at=now,
        )
        db.add(run)
        row.last_run_id = str(id)
        following = next_occurrence(definition.first_at, definition.repeat, now)
        if following is None:
            last = final_ordinal(definition.first_at, definition.repeat)
            if last is not None:
                row.skipped += max(0, last - row.next_ordinal)
            row.state = "completed"
            row.next_due_at = None
        else:
            row.skipped += max(0, following.ordinal - row.next_ordinal - 1)
            row.next_ordinal = following.ordinal
            row.next_due_at = following.due_at
            self._scheduler().enqueue_in_transaction(
                db, SchedulerContext(request_id="scheduled-read-" + str(request.id)), self.task(row)
            )
        if skipped:
            row.skipped += 1
        row.version += 1
        row.updated_at = now
        db.flush()
        retire_subscription_history(db, row, self, now)
        notify_database_work(db, WAKE_CHANNEL, "changed")
        return {"state": run.state, "run_id": run.id, "subscription_id": row.id}

    def delivery_guard(self, db: Session, owner: UUID, event: UUID) -> None:
        self.owner(db, owner, "read-subscription-delivery")
        repo = ReadSubscriptionRepository(db, self.namespace.namespace)
        run = repo.notice(event, owner)
        if run is None:
            raise DomainError("SUBSCRIPTION_UNAVAILABLE", "Scheduled result is unavailable", 409)
        row = repo.get(UUID(run.subscription_id))
        if (
            row is None
            or row.state not in ("active", "completed")
            or run.state != "ready"
            or run.reason in SILENT_RESULTS
            or self.now() > utc(run.scheduled_for) + timedelta(days=1)
        ):
            raise DomainError(
                "SUBSCRIPTION_UNAVAILABLE", "Scheduled result is stopped or expired", 409
            )
        marker = self.result(run, row).milestone
        if marker is not None and (
            marker.week_start is None
            or marker.week_end is None
            or not marker.week_start <= self.now() < marker.week_end
        ):
            raise DomainError("SUBSCRIPTION_UNAVAILABLE", "Quota week has ended", 409)
        self.sources.prepare(db, owner, self.definition(row))

    def event(
        self, db: Session, row: ReadSubscriptionRow, action: str, request_id: str, actor: str
    ) -> None:
        now = self.now()
        id = str(uuid4())
        payload = {
            "subscription_id": row.id,
            "owner_id": row.owner_id,
            "state": row.state,
            "version": row.version,
        }
        db.add(
            DomainEvent(
                event_id=id,
                event_type=action,
                event_version=1,
                aggregate_type="read_subscription",
                aggregate_id=row.id,
                aggregate_version=row.version,
                occurred_at=now,
                recorded_at=now,
                actor=actor,
                correlation_id=request_id,
                causation_id=row.id,
                payload=payload,
            )
        )
        db.flush()
        db.add(OutboxEntry(event_id=id, created_at=now))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=actor,
                action=action,
                target=row.id,
                request_id=request_id,
                recorded_at=now,
                changes=payload,
            )
        )
