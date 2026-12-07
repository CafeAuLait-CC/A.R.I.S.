"""Saved-report preview and explicitly scoped, event-driven Slack delivery."""

import argparse
import json
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, SecretStr, ValidationError, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from aris.apps.composition.weekly_channel_digest import (
    WeeklyChannelNotifications,
    WeeklyChannelTransport,
)
from aris.apps.ops.identity import read_private
from aris.apps.ops.identity_ui import LocalSlackSettings
from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.core.db import build_engine, check_database, session_factory
from aris.core.notifications.dispatch import NotificationDispatcher
from aris.core.notifications.schemas import NotificationLimits
from aris.core.notifications.service import NotificationService
from aris.core.relay.schemas import RelayLimits
from aris.core.relay.service import EventRelay
from aris.core.time import utc
from aris.interfaces.slack.notifications import SlackNotificationTransport
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.usage_digest_consumer import WeeklyDigestConsumer
from aris.modules.nova.usage_digest_schemas import EnqueueWeeklyDigest, WeeklyDigestSelection
from aris.modules.nova.usage_digest_service import WeeklyDigestService, WeeklyDigestTemplate


class WeeklyDigestConfig(AccessContract):
    enabled: bool = Field(default=False, strict=True)
    database_url: SecretStr = Field(min_length=1, repr=False)
    namespace: IdentityNamespace
    operator_user_id: UUID
    node_ids: tuple[str, ...] = Field(min_length=1, max_length=8)
    recipient_user_ids: tuple[UUID, ...] = Field(min_length=1, max_length=64)
    plan_ids: tuple[UUID, ...] = Field(default=(), max_length=8)
    slack_settings: Path | None = None
    notification_limits: NotificationLimits
    automatic_after: AwareDatetime | None = None
    node_recipient_user_ids: tuple[UUID, ...] = Field(default=(), max_length=64)
    relay_limits: RelayLimits | None = None
    channel_id: str | None = Field(default=None, pattern=r"^[CG][A-Z0-9]{1,127}$")
    channel_after: AwareDatetime | None = None

    @model_validator(mode="after")
    def explicit_scope(self) -> "WeeklyDigestConfig":
        if self.namespace.provider != "slack" or any(
            len(set(items)) != len(items)
            for items in (self.node_ids, self.recipient_user_ids, self.plan_ids)
        ):
            raise ValueError("weekly delivery requires an explicit unique Slack scope")
        try:
            url = make_url(self.database_url.get_secret_value())
        except ArgumentError:
            raise ValueError("weekly delivery database is invalid") from None
        if (
            url.drivername not in {"postgresql+psycopg", "sqlite+pysqlite"}
            or not url.database
            or url.database == ":memory:"
        ):
            raise ValueError("weekly delivery requires an explicit persistent database")
        if any(not node or len(node) > 128 for node in self.node_ids):
            raise ValueError("weekly delivery nodes are invalid")
        if len(set(self.node_recipient_user_ids)) != len(self.node_recipient_user_ids) or not set(
            self.node_recipient_user_ids
        ).issubset(self.recipient_user_ids):
            raise ValueError("node report recipients must be a unique subset of the delivery scope")
        if self.automatic_after is not None and self.node_recipient_user_ids:
            raise ValueError(
                "Automatic private digests are personal; use a channel for node totals"
            )
        if self.automatic_after is not None and (not self.plan_ids or self.relay_limits is None):
            raise ValueError("automatic delivery requires explicit plans and relay budgets")
        if self.automatic_after is not None and (
            len(self.recipient_user_ids) + (self.channel_id is not None) > 32
        ):
            raise ValueError("automatic delivery exceeds the consumer registration budget")
        if (self.channel_id is None) != (self.channel_after is None) or (
            self.channel_id is not None
            and (
                self.automatic_after is None or self.operator_user_id not in self.recipient_user_ids
            )
        ):
            raise ValueError("Channel delivery requires an explicit cutoff and scoped operator")
        return self


class WeeklyDigestRunner:
    """Wake on a saved report, process restart, or an actual pending retry deadline."""

    def __init__(
        self,
        relay: EventRelay,
        dispatcher: NotificationDispatcher,
        *,
        additional_dispatchers: tuple[NotificationDispatcher, ...] = (),
    ) -> None:
        self.relay, self.dispatcher = relay, dispatcher
        self.dispatchers = (dispatcher, *additional_dispatchers)
        self.clock = dispatcher.service.now
        self.wakeup = Event()

    def notify(self) -> None:
        self.wakeup.set()

    def drain(self) -> tuple[dict[str, JsonValue], datetime | None]:
        published = processed = delivered = attention = 0
        more = False
        for _ in range(64):
            publication = self.relay.publish_once()
            published += publication.published
            if not publication.published:
                break
        else:
            more = True
        for _ in range(128):
            delivery = self.relay.run_once()
            if delivery is None:
                break
            processed += delivery.state == "processed"
            attention += delivery.state in {"dead", "lost_claim"}
        else:
            more = True
        for dispatcher in self.dispatchers:
            for _ in range(128):
                notice = dispatcher.run_once()
                if notice is None:
                    break
                delivered += notice.state == "delivered"
                attention += notice.state in {"failed", "uncertain", "lost_claim"}
            else:
                more = True
        deadlines = [
            due
            for due in (self.relay.next_due_at(), *(d.next_due_at() for d in self.dispatchers))
            if due is not None
        ]
        if more:
            deadlines.append(self.clock())
        due = min(deadlines) if deadlines else None
        return {
            "state": "weekly_digest_processed",
            "published": published,
            "processed": processed,
            "delivered": delivered,
            "needs_attention": bool(attention),
            "next_due_at": due.isoformat() if due is not None else None,
        }, due

    def run(
        self, stopping: Callable[[], bool], emit: Callable[[dict[str, JsonValue]], None]
    ) -> None:
        failures = 0
        while not stopping():
            # Clear before processing so a report committed during the drain is not lost.
            self.wakeup.clear()
            try:
                result, due = self.drain()
                failures = 0
            except (DomainError, SQLAlchemyError):
                failures += 1
                due = self.clock() + timedelta(seconds=60) if failures < 3 else None
                result = {
                    "state": "weekly_digest_retry" if due else "weekly_digest_paused",
                    "needs_attention": True,
                }
            emit(result)
            if stopping():
                break
            self.wakeup.wait(max(0.0, (due - self.clock()).total_seconds()) if due else None)


def automatic_runner(
    config: WeeklyDigestConfig,
    sessions: sessionmaker[Session],
    *,
    clock: Callable[[], datetime] | None = None,
) -> WeeklyDigestRunner:
    if not config.enabled or config.automatic_after is None or config.relay_limits is None:
        raise ValueError("automatic weekly delivery is not enabled")
    if config.slack_settings is None:
        raise ValueError("automatic weekly delivery requires Slack settings")
    slack = read_private(config.slack_settings, LocalSlackSettings).settings()
    if slack.team_id != config.namespace.namespace:
        raise ValueError("automatic weekly delivery workspace differs")
    notifications = NotificationService(
        sessions,
        config.namespace,
        [WeeklyDigestTemplate()],
        clock=clock,
        recipient_user_ids=frozenset(config.recipient_user_ids),
    )
    service = WeeklyDigestService(
        notifications,
        UsageWindowReader(sessions, personal_node_projection=True, clock=clock),
        CoverageScheduleReader(
            sessions, config.plan_ids, include_node_for_personal=True, clock=clock
        ),
    )
    consumers = [
        WeeklyDigestConsumer(
            service,
            config.operator_user_id,
            recipient,
            "mine",
            config.node_ids,
            utc(config.automatic_after),
        )
        for recipient in config.recipient_user_ids
    ]
    extra = []
    if config.channel_id is not None:
        assert config.channel_after is not None
        channel_notes = WeeklyChannelNotifications(
            sessions,
            config.namespace,
            [WeeklyDigestTemplate(config.channel_id)],
            clock=clock,
            recipient_user_ids=frozenset({config.operator_user_id}),
        )
        channel_notes.channel_id = config.channel_id
        channel_service = WeeklyDigestService(
            channel_notes, service.windows, service.weeks, channel_id=config.channel_id
        )
        consumers.append(
            WeeklyDigestConsumer(
                channel_service,
                config.operator_user_id,
                config.operator_user_id,
                "node",
                config.node_ids,
                utc(config.channel_after),
                channel_id=config.channel_id,
            )
        )
        extra.append(
            NotificationDispatcher(
                channel_notes,
                config.notification_limits,
                WeeklyChannelTransport(slack, config.channel_id),
            )
        )
    relay = EventRelay(sessions, consumers, config.relay_limits, clock=clock)
    return WeeklyDigestRunner(
        relay,
        NotificationDispatcher(
            notifications, config.notification_limits, SlackNotificationTransport(slack)
        ),
        additional_dispatchers=tuple(extra),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--validate", action="store_true")
    action.add_argument("--preview", type=Path, metavar="SELECTION")
    action.add_argument("--enqueue", type=Path, metavar="REVIEWED_REQUEST")
    action.add_argument("--send-once", action="store_true")
    action.add_argument("--process-events-once", action="store_true")
    args = parser.parse_args(argv)
    engine = None
    try:
        config = read_private(args.config, WeeklyDigestConfig)
        if args.validate:
            print(json.dumps({"state": "configuration_valid", "enabled": config.enabled}))
            return 0
        if not config.enabled and not args.preview:
            print(json.dumps({"state": "paused", "notification_delivery": False}))
            return 0
        selection = read_private(args.preview, WeeklyDigestSelection) if args.preview else None
        request = read_private(args.enqueue, EnqueueWeeklyDigest) if args.enqueue else None
        chosen = selection or (request.selection if request else None)
        if chosen is not None and chosen.node_id not in config.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node is outside delivery scope", 403)
        engine = build_engine(config.database_url.get_secret_value())
        check_database(engine)
        sessions = session_factory(engine)
        if args.process_events_once:
            runner = automatic_runner(config, sessions)
            event_result, _ = runner.drain()
            print(json.dumps(event_result))
            return int(bool(event_result["needs_attention"]))
        notifications = NotificationService(
            sessions,
            config.namespace,
            [WeeklyDigestTemplate()],
            recipient_user_ids=frozenset(config.recipient_user_ids),
        )
        service = WeeklyDigestService(
            notifications,
            UsageWindowReader(sessions, personal_node_projection=True),
            CoverageScheduleReader(sessions, config.plan_ids, include_node_for_personal=True)
            if config.plan_ids
            else None,
        )
        actor = ActorContext(actor_id=config.operator_user_id, request_id="saved-weekly-digest-cli")
        if selection is not None:
            summary = service.preview(actor, selection)
            print(
                json.dumps(
                    {
                        "state": "preview",
                        "summary_fingerprint": summary.fingerprint,
                        "selection": selection.model_dump(mode="json"),
                        "content": WeeklyDigestTemplate()
                        .render(summary.model_dump(mode="json"))
                        .model_dump(),
                        "notification_delivery": False,
                    }
                )
            )
            return 0
        if request is not None:
            handle = service.enqueue(actor, request)
            print(json.dumps(handle.model_dump(mode="json")))
            return 0
        if config.slack_settings is None:
            raise DomainError("NOT_CONFIGURED", "Slack delivery is not configured", 503)
        slack = read_private(config.slack_settings, LocalSlackSettings).settings()
        if slack.team_id != config.namespace.namespace:
            raise DomainError("CONFLICT", "Slack delivery workspace differs", 409)
        result = NotificationDispatcher(
            notifications, config.notification_limits, SlackNotificationTransport(slack)
        ).run_once()
        print(json.dumps(result.model_dump(mode="json") if result else {"state": "idle"}))
        return 0 if result is None or result.state == "delivered" else 1
    except DomainError as error:
        print(json.dumps({"state": "failed", "code": error.code}), file=sys.stderr)
        return 1
    except (OSError, ValueError, ValidationError, SQLAlchemyError):
        print(
            json.dumps({"state": "failed", "code": "CONFIG_OR_DATABASE_UNAVAILABLE"}),
            file=sys.stderr,
        )
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
