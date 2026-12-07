"""Prepare explicit saved weekly summaries for a bounded set of registered recipients."""

import hashlib
from datetime import UTC, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import JsonValue
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction, transaction_savepoint
from aris.core.events import DomainEvent
from aris.core.notifications.schemas import (
    NoticeContent,
    NoticeField,
    NotificationHandle,
    NotificationIntent,
    NotificationTemplateDefinition,
)
from aris.core.notifications.service import NotificationService, NotificationTemplate
from aris.modules.lyra.sampling_coverage import NodeSamplingCoverage
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.usage_digest_repo import WeeklyDigestRepository
from aris.modules.nova.usage_digest_schemas import (
    EnqueueWeeklyDigest,
    WeeklyDigestSelection,
    WeeklyDigestSummary,
)


def _hours(value: int | None) -> str:
    if value is None:
        return "Unknown"
    rounded = (value * 1000 + 1_800_000_000) // 3_600_000_000
    whole, fraction = divmod(rounded, 1000)
    return f"{whole}.{fraction:03d} GPU h"


def _duration(value: int) -> str:
    if value == 0:
        return "0s"
    if value < 1_000_000:
        return "<1s"
    seconds = (value + 999_999) // 1_000_000
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return " ".join(f"{n}{unit}" for n, unit in ((hours, "h"), (minutes, "m"), (seconds, "s")) if n)


def _coverage(value: NodeSamplingCoverage) -> str:
    total = (
        value.confirmed_gpu_microseconds
        + value.unverified_gpu_microseconds
        + value.uncovered_gpu_microseconds
    )
    if not total:
        return "Not available"
    units = (value.confirmed_gpu_microseconds * 100_000 + total // 2) // total
    if value.unverified_gpu_microseconds or value.uncovered_gpu_microseconds:
        units = min(units, 99_999)
    return f"{units // 1000}.{units % 1000:03d}%"


class WeeklyDigestTemplate(NotificationTemplate):
    definition = NotificationTemplateDefinition(
        template_id="nova.usage.weekly_digest", revision="2"
    )

    def __init__(self, channel_id: str | None = None) -> None:
        if channel_id is not None:
            self.definition = NotificationTemplateDefinition(
                template_id="nova.usage.weekly_channel_digest."
                + hashlib.sha256(channel_id.encode()).hexdigest(),
                revision="1",
            )

    def render(self, parameters: dict[str, JsonValue]) -> NoticeContent:
        summary = WeeklyDigestSummary.model_validate(parameters)
        selected = summary.selection
        fields = [
            NoticeField(label="Recorded use", value=_hours(summary.verified_usage_microseconds))
        ]
        if summary.verified_gap_microseconds is not None:
            fields.extend(
                (
                    NoticeField(
                        label="Session occupancy",
                        value=_hours(summary.verified_session_microseconds),
                    ),
                    NoticeField(
                        label="Verified short gaps", value=_hours(summary.verified_gap_microseconds)
                    ),
                )
            )
        coverage = summary.sampling_coverage
        fields.append(
            NoticeField(
                label="Node sampling coverage",
                value=_coverage(coverage)
                if coverage
                else summary.coverage.capitalize() + " · breakdown unavailable",
            )
        )
        if coverage is not None:
            fields.extend(
                (
                    NoticeField(
                        label="Unverified GPU time",
                        value=_duration(coverage.unverified_gpu_microseconds),
                    ),
                    NoticeField(
                        label="Uncovered GPU time",
                        value=_duration(coverage.uncovered_gpu_microseconds),
                    ),
                )
            )
        notes = [
            ("Your use only. " if selected.mode == "mine" else "Node total. ")
            + "Sampling coverage includes busy and idle GPU time."
        ]
        if summary.verified_gap_microseconds is not None:
            notes[0] += " Session occupancy includes recorded use and verified short gaps."
        if summary.coverage != "complete":
            notes.append(
                "Some time remains unverified or uncovered; recorded use is a confirmed subtotal."
            )
        local = summary.saved_at.astimezone(ZoneInfo(selected.timezone))
        notes.append(f"Saved {local:%Y-%m-%d %H:%M} · {selected.timezone}")
        return NoticeContent(
            title="Your weekly GPU usage" if selected.mode == "mine" else "Weekly GPU usage",
            summary=f"{selected.node_id} · {selected.week} — {selected.week + timedelta(days=6)}",
            fields=tuple(fields),
            context=tuple(notes),
        )


class WeeklyDigestService:
    def __init__(
        self,
        notifications: NotificationService,
        windows: UsageWindowReader,
        weeks: CoverageScheduleReader | None,
        *,
        channel_id: str | None = None,
    ) -> None:
        if notifications.sessions is not windows.sessions or (
            weeks is not None and weeks.sessions is not windows.sessions
        ):
            raise ValueError("weekly digest services require one transaction owner")
        if notifications.recipient_user_ids is None:
            raise ValueError("weekly digest delivery requires explicit recipients")
        template = WeeklyDigestTemplate(channel_id)
        if set(notifications.templates) != {template.definition.template_id}:
            raise ValueError("weekly digest delivery requires its own notification registry")
        self.notifications, self.windows, self.weeks = notifications, windows, weeks
        self.sessions = notifications.sessions
        self.channel_id, self.template_id = channel_id, template.definition.template_id
        self.notifications.delivery_guard = self.require_delivery_in_transaction

    def require_delivery_in_transaction(
        self, db: Session, recipient_user_id: UUID, event_id: UUID
    ) -> None:
        """Recheck read access before the dispatcher performs external I/O."""
        event = WeeklyDigestRepository(db).event(str(event_id))
        if event is None or event.event_type != "nova.usage.weekly_digest_requested":
            raise DomainError("NOTIFICATION_CHANGED", "Digest request is missing", 409)
        selection = WeeklyDigestSelection.model_validate(event.payload["source"])
        if selection.event_id != event_id or selection.recipient_user_id != recipient_user_id:
            raise DomainError("NOTIFICATION_CHANGED", "Digest recipient differs", 409)
        actor = ActorContext(actor_id=event.actor, request_id=event.correlation_id)
        self._require_operator(db, actor, selection)
        self._require_recipient(db, actor, selection)

    def _require_recipient(
        self, db: Session, operator: ActorContext, selected: WeeklyDigestSelection
    ) -> None:
        recipient = ActorContext(
            actor_id=selected.recipient_user_id, request_id=operator.request_id
        )
        if selected.source == "window":
            self.windows.require_in_transaction(
                db,
                recipient,
                selected.node_id,
                selected.recipient_user_id if selected.mode == "mine" else None,
                selected.mode,
            )
        else:
            if self.weeks is None:
                raise DomainError("NOT_CONFIGURED", "Weekly reports are not configured", 503)
            self.weeks.require_report_in_transaction(db, recipient, selected.node_id, selected.mode)

    def _require_operator(
        self, db: Session, actor: ActorContext, selection: WeeklyDigestSelection
    ) -> None:
        if selection.channel_id != self.channel_id:
            raise DomainError("PERMISSION_DENIED", "Digest destination is outside this scope", 403)
        self.notifications.access.require_in_transaction(
            db,
            AccessRequest(
                user_id=actor.actor_id,
                permission="identity.manage",
                scope=AccessScope(type="global", id="*"),
            ),
        )
        if actor.actor_id != selection.recipient_user_id:
            self.notifications.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=actor.actor_id,
                    permission="usage.read_all",
                    scope=AccessScope(type="node", id=selection.node_id),
                ),
            )
        if not self.notifications.permits_recipient(str(selection.recipient_user_id)):
            raise DomainError("PERMISSION_DENIED", "Recipient is outside this delivery scope", 403)

    def preview_in_transaction(
        self, db: Session, operator: ActorContext, selection: WeeklyDigestSelection
    ) -> WeeklyDigestSummary:
        self._require_operator(db, operator, selection)
        recipient = ActorContext(
            actor_id=selection.recipient_user_id, request_id=operator.request_id
        )
        # Validate the current account/workspace target even for preview.
        self.notifications.target(db, str(selection.recipient_user_id))
        zone = ZoneInfo(selection.timezone)
        start = datetime.combine(selection.week, time.min, zone).astimezone(UTC)
        end = datetime.combine(selection.week + timedelta(days=7), time.min, zone).astimezone(UTC)
        if end > self.notifications.now():
            raise DomainError("VALIDATION_ERROR", "The selected week has not ended", 422)
        if selection.source == "window":
            saved = self.windows.read_in_transaction(
                db, recipient, selection.id, node_id=selection.node_id, mode=selection.mode
            )
            if (saved.query.start_at, saved.query.end_at, saved.query.timezone) != (
                start,
                end,
                selection.timezone,
            ):
                raise DomainError("CONFLICT", "Snapshot is outside the selected week", 409)
            result = WeeklyDigestSummary(
                selection=selection,
                sampling_coverage=NodeSamplingCoverage(
                    confirmed_gpu_microseconds=saved.covered_gpu_microseconds,
                    unverified_gpu_microseconds=saved.unknown_gpu_microseconds,
                    uncovered_gpu_microseconds=saved.uncovered_gpu_microseconds,
                ),
                saved_at=saved.created_at,
                coverage=saved.coverage,
                verified_usage_microseconds=saved.verified_usage_microseconds,
                total_usage_microseconds=saved.total_usage_microseconds,
            )
        else:
            if self.weeks is None:
                raise DomainError("NOT_CONFIGURED", "Saved weekly reports are not configured", 503)
            week = self.weeks.report_in_transaction(
                db, recipient, selection.id, node_id=selection.node_id, mode=selection.mode
            )
            if (week.start_at, week.end_at, week.timezone) != (start, end, selection.timezone):
                raise DomainError("CONFLICT", "Report is outside the selected week", 409)
            result = WeeklyDigestSummary(
                selection=selection,
                sampling_coverage=week.sampling_coverage,
                saved_at=week.saved_at,
                coverage=week.coverage,
                verified_usage_microseconds=week.verified_usage_microseconds,
                total_usage_microseconds=week.total_usage_microseconds,
                verified_gap_microseconds=week.verified_retained_gap_microseconds,
                verified_session_microseconds=week.verified_session_microseconds,
            )
        self._require_operator(db, operator, selection)
        return result

    def preview(
        self, operator: ActorContext, selection: WeeklyDigestSelection
    ) -> WeeklyDigestSummary:
        selection = WeeklyDigestSelection.model_validate(selection.model_dump(mode="json"))
        try:
            with self.sessions() as db:
                transaction_budget(db, 200, 2000, 15000)
                return self.preview_in_transaction(db, operator, selection)
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Weekly digest is unavailable", 503
            ) from None

    def enqueue_in_transaction(
        self, db: Session, operator: ActorContext, request: EnqueueWeeklyDigest
    ) -> NotificationHandle:
        """The relay owns the transaction, including its inbox and this intent."""
        request = EnqueueWeeklyDigest.model_validate(request.model_dump(mode="json"))
        summary = self.preview_in_transaction(db, operator, request.selection)
        if summary.fingerprint != request.expected_summary_fingerprint:
            raise DomainError("CONFLICT", "Weekly digest changed; preview it again", 409)
        selected = summary.selection
        now = self.notifications.now()
        with transaction_savepoint(db):
            WeeklyDigestRepository(db).request_event(
                summary,
                DomainEvent(
                    event_id=str(selected.event_id),
                    event_type="nova.usage.weekly_digest_requested",
                    event_version=1,
                    aggregate_type="saved_weekly_usage_digest",
                    aggregate_id=str(selected.id),
                    aggregate_version=1,
                    occurred_at=now,
                    recorded_at=now,
                    actor=str(operator.actor_id),
                    correlation_id=operator.request_id,
                    causation_id=str(selected.id),
                    payload={
                        "source": selected.model_dump(mode="json"),
                        "summary_fingerprint": summary.fingerprint,
                    },
                ),
            )
            result = self.notifications.enqueue(
                db,
                NotificationIntent(
                    event_id=selected.event_id,
                    recipient_user_id=selected.recipient_user_id,
                    template_id=self.template_id,
                    parameters=summary.model_dump(mode="json"),
                    request_id=operator.request_id,
                ),
            )
        self._require_operator(db, operator, selected)
        self._require_recipient(db, operator, selected)
        return result

    def enqueue(self, operator: ActorContext, request: EnqueueWeeklyDigest) -> NotificationHandle:
        try:
            with self.sessions() as db:
                transaction_budget(db, 200, 2000, 15000)
                result = self.enqueue_in_transaction(db, operator, request)
                commit_owned_transaction(db)
                return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Digest request is unavailable", 503
            ) from None
