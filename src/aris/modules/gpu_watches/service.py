"""One-shot owner subscriptions; current observations never grant a reservation."""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessRequest, AccessScope, ExternalSubject, ExternalUserLookup
from aris.core.access.service import AccessService
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.core.db_wakeup import notify_database_work
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.notifications.schemas import (
    NoticeContent,
    NotificationIntent,
    NotificationTemplateDefinition,
)
from aris.core.notifications.service import NotificationService, NotificationTemplate
from aris.core.time import utc
from aris.modules.gpu_watches.models import GpuWatchRow
from aris.modules.gpu_watches.repo import GpuWatchRepository
from aris.modules.gpu_watches.schemas import (
    GLOBAL,
    MAX_WAIT_SECONDS,
    PERMISSION,
    STABLE_SECONDS,
    TEMPLATE,
    WAKE_CHANNEL,
    CancelGpuWatch,
    CreateGpuWatch,
    FiredGpu,
    GpuWatchNotice,
    GpuWatchPage,
    GpuWatchQuery,
    GpuWatchView,
    WatchTick,
    notice_event_id,
)
from aris.modules.vega.activity_schemas import NodeActivityFact, NodeActivityQuery


class ActivityReader(Protocol):
    def read_in_transaction(self, db: Session, query: NodeActivityQuery) -> NodeActivityFact: ...


class GpuWatchTemplate(NotificationTemplate):
    definition = NotificationTemplateDefinition(template_id=TEMPLATE, revision="1")

    def render(self, parameters: dict[str, JsonValue]) -> NoticeContent:
        value = GpuWatchNotice.model_validate(parameters)
        return NoticeContent(
            title="GPU 空闲提醒",
            summary=f"{value.node_id} · GPU {value.index} · {value.model} 已连续采样观测为空闲。",
            context=(
                "这是你订阅的一次性提醒。硬件状态可能继续变化，请在门户查看实时状态和预约。",
                "采样时间：" + value.observed_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            ),
        )


class GpuWatchService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        users: tuple[str, ...],
        nodes: tuple[str, ...],
        source: ActivityReader,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if (
            namespace.provider != "slack"
            or not 1 <= len(users) <= 64
            or len(set(users)) != len(users)
        ):
            raise ValueError("GPU watches require an explicit bounded Slack member scope")
        if not 1 <= len(nodes) <= 8 or len(set(nodes)) != len(nodes):
            raise ValueError("GPU watches require explicit bounded nodes")
        self.sessions, self.namespace, self.clock, self.source = sessions, namespace, clock, source
        self.users, self.nodes = frozenset(users), nodes
        self.access = AccessService(sessions)
        self.runtime_available: Callable[[], bool] = lambda: True
        self.notifications = NotificationService(
            sessions,
            namespace,
            (GpuWatchTemplate(),),
            clock=clock,
            delivery_guard=self.delivery_guard,
        )

    def owner(self, db: Session, owner: UUID, node: str | None = None) -> None:
        target = self.access.external_target_in_transaction(
            db,
            ExternalUserLookup(
                user_id=owner, provider=self.namespace.provider, namespace=self.namespace.namespace
            ),
        )
        if target is None or target.subject.external_id not in self.users:
            raise DomainError(
                "PERMISSION_DENIED", "GPU watches are unavailable for this account", 403
            )
        self.access.require_in_transaction(
            db, AccessRequest(user_id=owner, permission=PERMISSION, scope=GLOBAL)
        )
        if node is not None:
            if node not in self.nodes:
                raise DomainError(
                    "PERMISSION_DENIED", "GPU watch node is outside this interface", 403
                )
            self._require_node(db, owner, node)

    def _require_node(self, db: Session, owner: UUID, node: str) -> None:
        self.access.require_in_transaction(
            db,
            AccessRequest(
                user_id=owner,
                permission="usage.read_general",
                scope=AccessScope(type="node", id=node),
            ),
        )

    def actor(self, db: Session, subject: ExternalSubject) -> UUID:
        if (subject.provider, subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ):
            raise DomainError("PERMISSION_DENIED", "GPU watch workspace differs", 403)
        principal = self.access.resolve_external_in_transaction(db, subject)
        if principal is None:
            raise DomainError("PERMISSION_DENIED", "GPU watch identity is unavailable", 403)
        self.owner(db, principal.user_id)
        return principal.user_id

    def actor_nodes(self, db: Session, subject: ExternalSubject) -> tuple[UUID, tuple[str, ...]]:
        # Resolve current membership and the global grant once per authorization pass.
        owner = self.actor(db, subject)
        result = []
        for node in self.nodes:
            try:
                self._require_node(db, owner, node)
            except DomainError as error:
                if error.status != 403:
                    raise
            else:
                result.append(node)
        return owner, tuple(result)

    def describe(self, db: Session, row: GpuWatchRow) -> GpuWatchView:
        notice = GpuWatchNotice.model_validate_json(row.fired_gpu) if row.fired_gpu else None
        delivery = (
            self.notifications.delivery_states_in_transaction(
                db, (UUID(row.fired_event_id),), UUID(row.owner_id)
            ).get(UUID(row.fired_event_id))
            if row.fired_event_id
            else None
        )
        return GpuWatchView.model_validate(
            dict(
                id=row.id,
                node_id=row.node_id,
                expires_at=utc(row.expires_at),
                created_at=utc(row.created_at),
                updated_at=utc(row.updated_at),
                version=row.version,
                state=row.state,
                fired_gpu=FiredGpu(
                    index=notice.index, model=notice.model, observed_at=notice.observed_at
                )
                if notice
                else None,
                delivery_state=delivery,
            )
        )

    def page(self, subject: ExternalSubject, query: GpuWatchQuery) -> GpuWatchPage:
        with self.sessions() as db:
            transaction_budget(db, 100, 1000, 3000)
            owner, allowed = self.actor_nodes(db, subject)
            if not allowed:
                raise DomainError("PERMISSION_DENIED", "No permitted GPU watch nodes", 403)
            rows = GpuWatchRepository(db, self.namespace.namespace).page(owner, query)
            items = tuple(
                self.describe(db, row) for row in rows[: query.limit] if row.node_id in allowed
            )
            if self.actor_nodes(db, subject) != (owner, allowed):
                raise DomainError("PERMISSION_DENIED", "GPU watch authorization changed", 403)
            return GpuWatchPage(
                items=items,
                next_before_id=UUID(rows[query.limit - 1].id) if len(rows) > query.limit else None,
            )

    def audit(
        self, db: Session, execution: CommandExecution, row: GpuWatchRow, action: str
    ) -> None:
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action=action,
                target=row.id,
                request_id=execution.request_id,
                recorded_at=utc(self.clock()),
                changes={
                    "node_id": row.node_id,
                    "version": row.version,
                    "expires_at": utc(row.expires_at).isoformat(),
                },
            )
        )

    def create(
        self, db: Session, execution: CommandExecution, request: CreateGpuWatch
    ) -> GpuWatchView:
        if not self.runtime_available():
            raise DomainError(
                "GPU_WATCH_UNAVAILABLE", "GPU watch processing is unavailable; retry later", 503
            )
        self.owner(db, execution.actor_id, request.node_id)
        if execution.scope != GLOBAL:
            raise DomainError("PERMISSION_DENIED", "GPU watch command scope differs", 403)
        now = utc(self.clock())
        if (
            not now + timedelta(minutes=1)
            <= request.expires_at
            <= now + timedelta(seconds=MAX_WAIT_SECONDS)
        ):
            raise DomainError(
                "GPU_WATCH_TIME_INVALID", "Choose a waiting period of up to 24 hours", 422
            )
        repo = GpuWatchRepository(db, self.namespace.namespace)
        repo.lock_capacity()
        self.owner(db, execution.actor_id, request.node_id)
        fp = hashlib.sha256(
            json.dumps(
                [
                    str(execution.actor_id),
                    self.namespace.model_dump(mode="json"),
                    request.model_dump(mode="json"),
                ],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        old = repo.get(request.id, lock=True)
        if old is not None:
            if old.owner_id != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "GPU watch was not found", 404)
            if old.fingerprint != fp:
                raise DomainError("CONFLICT", "GPU watch ID has different content", 409)
            return self.describe(db, old)
        if repo.waiting_node(execution.actor_id, request.node_id) is not None:
            raise DomainError("GPU_WATCH_EXISTS", "You are already watching this node", 409)
        if repo.waiting_count() >= 64:
            raise DomainError("GPU_WATCH_LIMIT", "GPU watch capacity reached; try later", 409)
        row = GpuWatchRow(
            id=str(request.id),
            namespace=self.namespace.namespace,
            owner_id=str(execution.actor_id),
            node_id=request.node_id,
            fingerprint=fp,
            expires_at=request.expires_at,
            created_at=now,
            updated_at=now,
            state="waiting",
            version=1,
            sample_seq=0,
            samples=0,
        )
        db.add(row)
        db.flush()
        self.audit(db, execution, row, "gpu.watch.created")
        notify_database_work(db, WAKE_CHANNEL, "changed")
        return self.describe(db, row)

    def cancel(
        self, db: Session, execution: CommandExecution, request: CancelGpuWatch
    ) -> GpuWatchView:
        self.owner(db, execution.actor_id)
        if execution.scope != GLOBAL:
            raise DomainError("PERMISSION_DENIED", "GPU watch command scope differs", 403)
        row = GpuWatchRepository(db, self.namespace.namespace).get(request.id, lock=True)
        if row is None or row.owner_id != str(execution.actor_id):
            raise DomainError("NOT_FOUND", "GPU watch was not found", 404)
        self.owner(db, execution.actor_id)
        if row.version != request.expected_version or row.state != "waiting":
            raise DomainError("CONFLICT", "GPU watch changed or has already completed", 409)
        row.state, row.updated_at, row.version = "cancelled", utc(self.clock()), row.version + 1
        self.reset_candidate(row)
        self.audit(db, execution, row, "gpu.watch.cancelled")
        notify_database_work(db, WAKE_CHANNEL, "changed")
        return self.describe(db, row)

    @staticmethod
    def reset_candidate(row: GpuWatchRow) -> None:
        row.candidate_gpu, row.candidate_since, row.samples = None, None, 0

    def advance(self, row: GpuWatchRow, fact: NodeActivityFact, now: datetime) -> bool:
        if fact.node_id != row.node_id:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "GPU watch observation node differs", 503)
        if not self.fresh(fact, now):
            changed = row.candidate_gpu is not None
            self.reset_candidate(row)
            return changed
        same_agent = row.sample_agent == fact.agent_id
        assert fact.observed_at is not None and fact.agent_id is not None
        if same_agent and fact.sample_seq <= row.sample_seq:
            if fact.sample_seq < row.sample_seq:
                changed = row.candidate_gpu is not None
                self.reset_candidate(row)
                return changed
            return False
        previous = utc(row.sample_at) if row.sample_at else None
        if (
            not same_agent
            or previous is None
            or not 0 < (fact.observed_at - previous).total_seconds() < fact.stale_after_seconds
        ):
            self.reset_candidate(row)
        row.sample_agent, row.sample_seq, row.sample_at = (
            fact.agent_id,
            fact.sample_seq,
            fact.observed_at,
        )
        idle = [gpu for gpu in fact.gpus if gpu.state == "idle"]
        candidate = next(
            (gpu for gpu in idle if gpu.gpu_uuid == row.candidate_gpu), idle[0] if idle else None
        )
        if candidate is None:
            self.reset_candidate(row)
        elif candidate.gpu_uuid != row.candidate_gpu:
            row.candidate_gpu, row.candidate_since, row.samples = (
                candidate.gpu_uuid,
                fact.observed_at,
                1,
            )
        else:
            row.samples += 1
        row.updated_at = now
        return True

    @staticmethod
    def fresh(fact: NodeActivityFact, now: datetime) -> bool:
        return bool(
            fact.current
            and fact.observed_at is not None
            and fact.agent_id is not None
            and 0 <= (now - fact.generated_at).total_seconds() < fact.stale_after_seconds
            and 0 <= (now - fact.observed_at).total_seconds() < fact.stale_after_seconds
            and fact.observed_at <= fact.generated_at
        )

    def fire(self, db: Session, row: GpuWatchRow, fact: NodeActivityFact) -> None:
        gpu = next(g for g in fact.gpus if g.gpu_uuid == row.candidate_gpu and g.state == "idle")
        assert fact.observed_at is not None
        now = utc(self.clock())
        event = notice_event_id(UUID(row.id))
        notice = GpuWatchNotice(
            id=UUID(row.id),
            node_id=row.node_id,
            index=gpu.index,
            model=gpu.model,
            observed_at=fact.observed_at,
        )
        db.add(
            DomainEvent(
                event_id=str(event),
                event_type="gpu.watch.observed_idle",
                event_version=1,
                aggregate_type="gpu_watch",
                aggregate_id=row.id,
                aggregate_version=row.version + 1,
                occurred_at=fact.observed_at,
                recorded_at=now,
                actor="system:gpu-watch",
                correlation_id="gpu-watch-" + row.id,
                causation_id=row.id,
                payload={
                    "node_id": row.node_id,
                    "gpu_uuid": gpu.gpu_uuid,
                    "sample_seq": fact.sample_seq,
                    "sample_agent": fact.agent_id,
                    "stable_since": utc(row.candidate_since).isoformat()
                    if row.candidate_since
                    else None,
                    "samples": row.samples,
                },
            )
        )
        db.flush()
        row.state, row.version, row.updated_at = "notified", row.version + 1, now
        row.fired_event_id, row.fired_gpu = str(event), notice.model_dump_json()
        db.add(OutboxEntry(event_id=str(event), created_at=now))
        self.notifications.enqueue(
            db,
            NotificationIntent(
                event_id=event,
                recipient_user_id=UUID(row.owner_id),
                template_id=TEMPLATE,
                parameters=notice.model_dump(mode="json"),
                request_id="gpu-watch-" + row.id,
            ),
        )

    def tick(self) -> WatchTick:
        with self.sessions.begin() as db:
            transaction_budget(db, 100, 1500, 6000)
            repo = GpuWatchRepository(db, self.namespace.namespace)
            changed = notified = 0
            facts: dict[str, NodeActivityFact | None] = {}
            for row in repo.waiting():
                now = utc(self.clock())
                if now < utc(row.created_at):
                    raise DomainError(
                        "DEPENDENCY_UNAVAILABLE", "GPU watch clock moved backwards", 503
                    )
                if now >= utc(row.expires_at):
                    row.state, row.version, row.updated_at = "expired", row.version + 1, now
                    self.reset_candidate(row)
                    changed += 1
                    continue
                try:
                    self.owner(db, UUID(row.owner_id), row.node_id)
                except DomainError as error:
                    if error.status not in {403, 404}:
                        raise
                    row.state, row.version, row.updated_at = "stopped", row.version + 1, now
                    self.reset_candidate(row)
                    changed += 1
                    continue
                if row.node_id not in facts:
                    try:
                        facts[row.node_id] = self.source.read_in_transaction(
                            db, NodeActivityQuery(node_id=row.node_id)
                        )
                    except DomainError as error:
                        if error.status != 503:
                            raise
                        facts[row.node_id] = None
                fact = facts[row.node_id]
                if fact is None:
                    if row.candidate_gpu is not None:
                        self.reset_candidate(row)
                        changed += 1
                    continue
                changed += int(self.advance(row, fact, utc(self.clock())))
                if (
                    row.candidate_since is not None
                    and row.samples >= 2
                    and fact.observed_at is not None
                    and (fact.observed_at - utc(row.candidate_since)).total_seconds()
                    >= STABLE_SECONDS
                ):
                    if utc(self.clock()) >= utc(row.expires_at):
                        row.state, row.version, row.updated_at = (
                            "expired",
                            row.version + 1,
                            utc(self.clock()),
                        )
                        self.reset_candidate(row)
                    else:
                        self.fire(db, row, fact)
                        notified += 1
            db.flush()
            due = repo.next_due_at()
            return WatchTick(
                waiting=repo.waiting_count(),
                changed=changed,
                notified=notified,
                next_due_at=utc(due) if due is not None else None,
            )

    def delivery_guard(self, db: Session, owner: UUID, event: UUID) -> None:
        row = GpuWatchRepository(db, self.namespace.namespace).by_event(event)
        if (
            row is None
            or row.owner_id != str(owner)
            or row.state != "notified"
            or utc(self.clock()) >= utc(row.expires_at)
        ):
            raise DomainError("GPU_WATCH_UNAVAILABLE", "GPU watch has ended or changed", 409)
        self.owner(db, owner, row.node_id)
        fact = self.source.read_in_transaction(db, NodeActivityQuery(node_id=row.node_id))
        if (
            fact.node_id != row.node_id
            or not self.fresh(fact, utc(self.clock()))
            or not any(g.gpu_uuid == row.candidate_gpu and g.state == "idle" for g in fact.gpus)
        ):
            raise DomainError(
                "GPU_WATCH_UNAVAILABLE", "GPU is no longer freshly observed idle", 409
            )
