import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import JsonValue
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessRequest, ExternalSubject, ExternalUserLookup
from aris.core.access.service import AccessService
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.db_wakeup import notify_database_work
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.notifications.schemas import (
    NoticeContent,
    NoticeField,
    NotificationIntent,
    NotificationTemplateDefinition,
)
from aris.core.notifications.service import NotificationService, NotificationTemplate
from aris.core.scheduler.schemas import ScheduledTask, SchedulerContext, task_identity
from aris.core.scheduler.service import SchedulerService
from aris.core.time import utc
from aris.modules.reminders.models import ReminderRow
from aris.modules.reminders.repo import ReminderRepository
from aris.modules.reminders.schemas import (
    GLOBAL,
    KIND,
    MAX_REMINDER_DAYS,
    PERMISSION,
    WAKE_CHANNEL,
    CancelReminder,
    CreateReminder,
    PreviewReminderCancellation,
    PreviewReminderCreation,
    PreviewReminderReplacement,
    RecurrenceView,
    ReminderPage,
    ReminderPreview,
    ReminderQuery,
    ReminderView,
    ReplacedReminder,
    ReplaceReminder,
    event_id,
    fingerprint,
)
from aris.modules.reminders.series_service import ReminderSeriesService


class ReminderTemplate(NotificationTemplate):
    definition = NotificationTemplateDefinition(template_id="reminder.personal.once", revision="1")

    def render(self, parameters: dict[str, JsonValue]) -> NoticeContent:
        request = CreateReminder.model_validate(parameters)
        return NoticeContent(
            title="Your reminder",
            summary=request.text,
            fields=(
                NoticeField(
                    label="Scheduled for", value=request.due_at.strftime("%Y-%m-%d %H:%M:%S UTC")
                ),
            ),
        )


class ReminderService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        allowed_users: tuple[str, ...],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if (
            namespace.provider != "slack"
            or not allowed_users
            or len(allowed_users) > 64
            or len(set(allowed_users)) != len(allowed_users)
        ):
            raise ValueError("Personal reminders require an explicit bounded Slack user scope")
        self.sessions, self.namespace, self.allowed_users = (
            sessions,
            namespace,
            frozenset(allowed_users),
        )
        self.clock = clock or (lambda: datetime.now(UTC))
        self.kind = (
            KIND
            + "."
            + sha256((namespace.provider + "/" + namespace.namespace).encode()).hexdigest()[:16]
        )
        self.access = AccessService(sessions)
        self.series = ReminderSeriesService(self)
        self.scheduler: SchedulerService | None = None
        self.notifications = NotificationService(
            sessions,
            namespace,
            (ReminderTemplate(),),
            clock=self.clock,
            delivery_guard=self.delivery_guard,
        )

    def owner(self, session: Session, owner: UUID) -> None:
        target = self.access.external_target_in_transaction(
            session,
            ExternalUserLookup(
                user_id=owner, provider=self.namespace.provider, namespace=self.namespace.namespace
            ),
        )
        if target is None or target.subject.external_id not in self.allowed_users:
            raise DomainError(
                "PERMISSION_DENIED", "Personal reminders are unavailable for this account", 403
            )
        self.access.require_in_transaction(
            session, AccessRequest(user_id=owner, permission=PERMISSION, scope=GLOBAL)
        )

    def actor(self, session: Session, subject: ExternalSubject) -> UUID:
        if (subject.provider, subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ):
            raise DomainError("PERMISSION_DENIED", "Reminder workspace differs", 403)
        principal = self.access.resolve_external_in_transaction(session, subject)
        if principal is None:
            raise DomainError("PERMISSION_DENIED", "Current reminder owner is unavailable", 403)
        self.owner(session, principal.user_id)
        return principal.user_id

    @staticmethod
    def view(
        row: ReminderRow, delivery: str | None = None, *, repeat: RecurrenceView | None = None
    ) -> ReminderView:
        saved = CreateReminder(id=UUID(row.id), due_at=utc(row.due_at), text=row.body)
        if fingerprint(saved, UUID(row.owner_id), row.namespace) != row.fingerprint:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Reminder content differs from its saved definition", 503
            )
        return ReminderView.model_validate(
            {
                "id": row.id,
                "due_at": utc(row.due_at),
                "text": row.body,
                "state": row.state,
                "version": row.version,
                "created_at": utc(row.created_at),
                "updated_at": utc(row.updated_at),
                "delivery": delivery,
                "repeat": repeat,
            }
        )

    def describe(self, db: Session, row: ReminderRow) -> ReminderView:
        return self.view(row, repeat=self.series.info(db, row))

    def read(self, subject: ExternalSubject, query: ReminderQuery) -> ReminderPage:
        query = ReminderQuery.model_validate(query.model_dump(mode="json"))
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                owner = self.actor(db, subject)
                rows = ReminderRepository(db).page(owner, self.namespace.namespace, query)
                selected = rows[: query.limit]
                repeats = self.series.page(db, selected)
                states = self.notifications.delivery_states_in_transaction(
                    db, tuple(UUID(row.notice_event_id) for row in selected), owner
                )
                result = ReminderPage(
                    reminders=tuple(
                        self.view(
                            row, states.get(UUID(row.notice_event_id)), repeat=repeats.get(row.id)
                        )
                        for row in selected
                    ),
                    next_cursor=UUID(selected[-1].id) if len(rows) > query.limit else None,
                    read_at=self.clock(),
                )
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                if self.actor(db, subject) != owner:
                    raise DomainError("PERMISSION_DENIED", "Reminder identity changed", 403)
            return result
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Personal reminders are unavailable", 503
            ) from None

    def preview_creation(
        self, actor: ExternalCommandActor, query: PreviewReminderCreation
    ) -> ReminderPreview:
        return self._preview(actor, query)

    def preview_cancellation(
        self, actor: ExternalCommandActor, query: PreviewReminderCancellation
    ) -> ReminderPreview:
        return self._preview(actor, query)

    def preview_replacement(
        self, actor: ExternalCommandActor, query: PreviewReminderReplacement
    ) -> ReminderPreview:
        return self._preview(actor, query)

    def _preview(
        self,
        actor: ExternalCommandActor,
        query: PreviewReminderCreation | PreviewReminderCancellation | PreviewReminderReplacement,
    ) -> ReminderPreview:
        actor = ExternalCommandActor.model_validate(actor.model_dump(mode="json"))
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                owner = self.actor(db, actor.subject)
                repo = ReminderRepository(db)
                now = utc(self.clock())
                previous = None
                if isinstance(query, PreviewReminderReplacement):
                    change = PreviewReminderReplacement.model_validate(
                        query.model_dump(mode="json")
                    )
                    row = repo.get(change.id)
                    if (
                        row is None
                        or row.owner_id != str(owner)
                        or row.namespace != self.namespace.namespace
                    ):
                        raise DomainError("NOT_FOUND", "Reminder was not found", 404)
                    previous = self.describe(db, row)
                    if previous.state != "scheduled":
                        raise DomainError(
                            "CONFLICT", "This reminder has changed or delivery has started", 409
                        )
                    rule = previous.repeat.rule if previous.repeat is not None else None
                    repeat = None if change.clear_repeat else change.repeat or rule
                    try:
                        query = PreviewReminderCreation(
                            id=change.replacement_id,
                            due_at=change.due_at or previous.due_at,
                            text=change.text if change.text is not None else previous.text,
                            repeat=repeat,
                        )
                    except ValueError:
                        raise DomainError(
                            "REMINDER_TIME_INVALID",
                            "Choose a valid replacement time and repeat rule",
                            422,
                        ) from None
                    if (query.due_at, query.text, query.repeat) == (
                        previous.due_at,
                        previous.text,
                        rule,
                    ):
                        raise DomainError("VALIDATION_ERROR", "Choose a reminder change", 422)
                if isinstance(query, PreviewReminderCreation):
                    query = PreviewReminderCreation.model_validate(query.model_dump(mode="json"))
                    if (
                        not now + timedelta(minutes=1)
                        <= query.due_at
                        <= now + timedelta(days=MAX_REMINDER_DAYS)
                    ):
                        raise DomainError(
                            "REMINDER_TIME_INVALID",
                            "Choose a time between one minute and 366 days from now",
                            422,
                        )
                    encoded = json.dumps(
                        query.model_dump(mode="json", exclude_none=True),
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    if previous is not None:
                        encoded = str(previous.id) + "/" + str(previous.version) + "/" + encoded
                    id = query.id or uuid5(
                        NAMESPACE_URL,
                        "aris.reminder.preview/"
                        + str(owner)
                        + "/"
                        + actor.request_id
                        + "/"
                        + sha256(encoded.encode()).hexdigest(),
                    )
                    old = repo.get(id)
                    if old is not None:
                        if old.owner_id != str(owner) or old.namespace != self.namespace.namespace:
                            raise DomainError("NOT_FOUND", "Reminder was not found", 404)
                        raise DomainError("CONFLICT", "This reminder has already been saved", 409)
                    if repo.scheduled_count(owner, self.namespace.namespace) >= (
                        101 if previous is not None else 100
                    ):
                        raise DomainError(
                            "REMINDER_LIMIT",
                            "You already have one hundred scheduled reminders",
                            409,
                        )
                    created = CreateReminder(
                        id=id, due_at=query.due_at, text=query.text, repeat=query.repeat
                    )
                    if previous is None:
                        result = ReminderPreview(
                            operation="create",
                            command="reminder.create_own",
                            parameters=created,
                            generated_at=now,
                        )
                    else:
                        result = ReminderPreview(
                            operation="replace",
                            command="reminder.replace_own",
                            parameters=ReplaceReminder(
                                previous=CancelReminder(
                                    id=previous.id,
                                    expected_version=previous.version,
                                    expected_series_version=(
                                        previous.repeat.series_version if previous.repeat else None
                                    ),
                                ),
                                replacement=created,
                            ),
                            reminder=previous,
                            generated_at=now,
                        )
                else:
                    query = PreviewReminderCancellation.model_validate(
                        query.model_dump(mode="json")
                    )
                    row = repo.get(query.id)
                    if (
                        row is None
                        or row.owner_id != str(owner)
                        or row.namespace != self.namespace.namespace
                    ):
                        raise DomainError("NOT_FOUND", "Reminder was not found", 404)
                    view = self.describe(db, row)
                    if view.state != "scheduled":
                        raise DomainError(
                            "CONFLICT", "This reminder has changed or delivery has started", 409
                        )
                    result = ReminderPreview(
                        operation="cancel",
                        command="reminder.cancel_own",
                        parameters=CancelReminder(
                            id=view.id,
                            expected_version=view.version,
                            expected_series_version=(
                                view.repeat.series_version if view.repeat is not None else None
                            ),
                        ),
                        reminder=view,
                        generated_at=now,
                    )
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 3000)
                if self.actor(db, actor.subject) != owner:
                    raise DomainError("PERMISSION_DENIED", "Reminder owner changed", 403)
            return result
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Reminder preview is unavailable", 503
            ) from None

    @staticmethod
    def audit(
        db: Session, execution: CommandExecution, row: ReminderRow, action: str, at: datetime
    ) -> None:
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action=action,
                target=row.id,
                request_id=execution.request_id,
                recorded_at=at,
                changes={"version": row.version, "due_at": utc(row.due_at).isoformat()},
            )
        )

    def create_in_transaction(
        self, db: Session, execution: CommandExecution, request: CreateReminder
    ) -> ReminderView:
        self.owner(db, execution.actor_id)
        if execution.scope != GLOBAL or self.scheduler is None:
            raise DomainError("PERMISSION_DENIED", "Reminder command scope differs", 403)
        request = CreateReminder.model_validate(request.model_dump(mode="json"))
        repo = ReminderRepository(db)
        repo.lock_owner(execution.actor_id, self.namespace.namespace)
        if request.repeat is not None:
            return self.series.start(db, execution, request)
        row, created = self._create_instance(db, execution.actor_id, execution.request_id, request)
        if created:
            self.audit(db, execution, row, "reminder.created", utc(row.created_at))
        return self.view(row)

    def _create_instance(
        self,
        db: Session,
        owner: UUID,
        request_id: str,
        request: CreateReminder,
        *,
        series_id: str | None = None,
        series_ordinal: int | None = None,
        minimum_delay: timedelta = timedelta(minutes=1),
    ) -> tuple[ReminderRow, bool]:
        """Caller holds the owner lock; the outer service owns the transaction."""
        if request.repeat is not None or (series_id is None) != (series_ordinal is None):
            raise ValueError("An instance requires plain content and a matching series position")
        if self.scheduler is None:
            raise DomainError("PERMISSION_DENIED", "Reminder scheduler is unavailable", 403)
        repo = ReminderRepository(db)
        old = repo.get(request.id, lock=True)
        fp = fingerprint(request, owner, self.namespace.namespace)
        if old is not None:
            if old.owner_id != str(owner) or old.namespace != self.namespace.namespace:
                raise DomainError("NOT_FOUND", "Reminder was not found", 404)
            if old.fingerprint != fp or (old.series_id, old.series_ordinal) != (
                series_id,
                series_ordinal,
            ):
                raise DomainError("CONFLICT", "Reminder ID has different content", 409)
            if old.state != "scheduled":
                raise DomainError("CONFLICT", "This reminder has already been handled", 409)
            return old, False
        now = utc(self.clock())
        if request.due_at <= now or not now + minimum_delay <= request.due_at <= now + timedelta(
            days=MAX_REMINDER_DAYS
        ):
            raise DomainError(
                "REMINDER_TIME_INVALID",
                "Choose a time between one minute and 366 days from now",
                422,
            )
        if repo.scheduled_count(owner, self.namespace.namespace) >= 100:
            raise DomainError(
                "REMINDER_LIMIT", "You already have one hundred scheduled reminders", 409
            )
        row = ReminderRow(
            id=str(request.id),
            namespace=self.namespace.namespace,
            owner_id=str(owner),
            notice_event_id=str(event_id(request.id)),
            body=request.text,
            fingerprint=fp,
            due_at=request.due_at,
            created_at=now,
            updated_at=now,
            state="scheduled",
            version=1,
            series_id=series_id,
            series_ordinal=series_ordinal,
        )
        repo.add(row)
        db.flush()
        self.scheduler.enqueue_in_transaction(
            db,
            SchedulerContext(request_id=request_id),
            ScheduledTask(
                key="personal.reminder/" + str(request.id),
                kind=self.kind,
                owner_id=owner,
                scope=GLOBAL,
                scheduled_for=request.due_at,
                payload={"reminder_id": str(request.id)},
            ),
        )
        notify_database_work(db, WAKE_CHANNEL, "changed")
        return row, True

    def cancel_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        request: CancelReminder,
        *,
        allow_replay: bool = True,
    ) -> ReminderView:
        self.owner(db, execution.actor_id)
        if execution.scope != GLOBAL or self.scheduler is None:
            raise DomainError("PERMISSION_DENIED", "Reminder command scope differs", 403)
        # Scheduler execution and cancellation both take job, owner, then instance.
        self.scheduler.cancel_in_transaction(
            db,
            SchedulerContext(request_id=execution.request_id),
            task_identity("personal.reminder/" + str(request.id)),
            execution.actor_id,
        )
        repo = ReminderRepository(db)
        repo.lock_owner(execution.actor_id, self.namespace.namespace)
        row = repo.get(request.id, lock=True)
        if (
            row is None
            or row.owner_id != str(execution.actor_id)
            or row.namespace != self.namespace.namespace
        ):
            raise DomainError("NOT_FOUND", "Reminder was not found", 404)
        if not allow_replay and (
            row.state != "scheduled" or row.version != request.expected_version
        ):
            raise DomainError("CONFLICT", "Reminder has changed or delivery has started", 409)
        series = self.series.prepare_stop(db, row, request)
        if row.state == "cancelled" and row.version == request.expected_version + 1:
            return self.describe(db, row)
        if row.state != "scheduled" or row.version != request.expected_version:
            raise DomainError("CONFLICT", "Reminder has changed or delivery has started", 409)
        row.state = "cancelled"
        row.version += 1
        row.updated_at = utc(self.clock())
        self.series.stop(db, series, execution, utc(row.updated_at))
        self.audit(db, execution, row, "reminder.cancelled", row.updated_at)
        notify_database_work(db, WAKE_CHANNEL, "changed")
        return self.describe(db, row)

    def replace_in_transaction(
        self, db: Session, execution: CommandExecution, request: ReplaceReminder
    ) -> ReplacedReminder:
        request = ReplaceReminder.model_validate(request.model_dump(mode="json"))
        previous = self.cancel_in_transaction(db, execution, request.previous, allow_replay=False)
        # The owner lock remains held. A replacement may never adopt an existing reminder.
        if ReminderRepository(db).get(request.replacement.id) is not None:
            raise DomainError("CONFLICT", "The replacement reminder already exists", 409)
        replacement = self.create_in_transaction(db, execution, request.replacement)
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action="reminder.replaced",
                target=str(previous.id),
                request_id=execution.request_id,
                recorded_at=utc(self.clock()),
                changes={
                    "previous_version": previous.version,
                    "replacement_id": str(replacement.id),
                    "replacement_version": replacement.version,
                },
            )
        )
        return ReplacedReminder(previous=previous, reminder=replacement)

    def delivery_guard(self, db: Session, owner: UUID, event: UUID) -> None:
        self.owner(db, owner)
        row = ReminderRepository(db).notice(owner, self.namespace.namespace, event)
        if (
            row is None
            or row.state != "dispatching"
            or utc(self.clock()) > utc(row.due_at) + timedelta(days=1)
        ):
            raise DomainError(
                "REMINDER_UNAVAILABLE", "Reminder is cancelled, expired or unavailable", 409
            )
        view = self.describe(db, row)
        if view.repeat is not None and view.repeat.state == "cancelled":
            raise DomainError("REMINDER_UNAVAILABLE", "Recurring reminder was stopped", 409)

    def validate(self, request: ScheduledTask) -> None:
        if (
            request.kind != self.kind
            or request.scope != GLOBAL
            or set(request.payload) != {"reminder_id"}
            or request.key != "personal.reminder/" + str(UUID(str(request.payload["reminder_id"])))
        ):
            raise ValueError("Reminder task differs")

    def execute_in_transaction(
        self, db: Session, request: ScheduledTask, deadline: float
    ) -> dict[str, JsonValue]:
        self.validate(request)
        repo = ReminderRepository(db)
        repo.lock_owner(request.owner_id, self.namespace.namespace)
        row = repo.get(UUID(str(request.payload["reminder_id"])), lock=True)
        if (
            row is None
            or row.owner_id != str(request.owner_id)
            or row.namespace != self.namespace.namespace
            or utc(row.due_at) != request.scheduled_for
        ):
            raise DomainError("REMINDER_UNAVAILABLE", "Reminder task differs", 409)
        if row.state != "scheduled":
            return {"state": row.state}
        self.owner(db, request.owner_id)
        now = utc(self.clock())
        if now < request.scheduled_for:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Reminder is not due", 503)
        row.state = "expired" if now > request.scheduled_for + timedelta(days=1) else "dispatching"
        row.version += 1
        row.updated_at = now
        if row.state == "dispatching":
            db.add(
                DomainEvent(
                    event_id=row.notice_event_id,
                    event_type="reminder.due",
                    event_version=1,
                    aggregate_type="personal_reminder",
                    aggregate_id=row.id,
                    aggregate_version=row.version,
                    occurred_at=now,
                    recorded_at=now,
                    actor="system:reminders",
                    correlation_id="reminder-" + row.id,
                    causation_id=str(request.id),
                    payload={
                        "reminder_id": row.id,
                        "owner_id": row.owner_id,
                        "due_at": utc(row.due_at).isoformat(),
                    },
                )
            )
            db.flush()
            db.add(OutboxEntry(event_id=row.notice_event_id, created_at=now))
            content = CreateReminder(id=UUID(row.id), due_at=utc(row.due_at), text=row.body)
            self.notifications.enqueue(
                db,
                NotificationIntent(
                    event_id=UUID(row.notice_event_id),
                    recipient_user_id=request.owner_id,
                    template_id=ReminderTemplate.definition.template_id,
                    parameters=cast(dict[str, JsonValue], content.model_dump(mode="json")),
                    request_id="reminder-" + row.id,
                ),
            )
        self.series.advance(db, row, "reminder-repeat-" + str(request.id), now)
        return {"state": row.state, "reminder_id": row.id}
