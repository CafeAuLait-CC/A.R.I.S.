"""Explicit saved-report preview, enqueue and single-attempt private Slack delivery."""

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

from pydantic import Field, SecretStr, ValidationError, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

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
from aris.interfaces.slack.notifications import SlackNotificationTransport
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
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
        return self


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--validate", action="store_true")
    action.add_argument("--preview", type=Path, metavar="SELECTION")
    action.add_argument("--enqueue", type=Path, metavar="REVIEWED_REQUEST")
    action.add_argument("--send-once", action="store_true")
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
