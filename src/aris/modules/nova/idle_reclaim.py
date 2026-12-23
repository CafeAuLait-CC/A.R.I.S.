"""Reservation-only reclaim. No process control or implicit delivery success."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope, ExternalSubject
from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.core.notifications.schemas import NotificationDeliveryError, TransportReceipt
from aris.core.notifications.service import NotificationService
from aris.core.time import utc
from aris.modules.nova.idle_history import IDLE_ACTOR
from aris.modules.nova.idle_reclaim_repo import IdleNotice, IdleReclaimRepository
from aris.modules.nova.models import Reservation
from aris.modules.nova.policy_enforcement_schemas import PolicyEnforcementRuntime
from aris.modules.nova.policy_schemas import IdleReclaimRules
from aris.modules.nova.quota_settings_service import idle_reclaim_in_transaction
from aris.modules.nova.reservation_service import record_reduction
from aris.modules.vega.idle_evidence import IdleEvidence, VegaIdleEvidence
from aris.modules.vega.target_schemas import GpuTargetQuery
from aris.modules.vega.target_service import VegaTargetService


class NoticeTransport(Protocol):
    def send(
        self,
        *,
        target: ExternalSubject,
        notice_id: UUID,
        node_id: str,
        gpu_index: int,
        end_at: datetime,
        timezone: str,
        observation_seconds: int,
        grace_seconds: int,
    ) -> TransportReceipt: ...


@dataclass(frozen=True)
class Window:
    booking: Reservation
    version: int
    selection: UUID
    rule: IdleReclaimRules
    node: str
    index: int
    timezone: str

    def matches(self, state: IdleNotice) -> bool:
        return (
            self.version == state.version
            and self.selection == state.selection
            and self.rule == state.rules
            and str(state.owner_id) == self.booking.owner_id
            and str(state.reservation_id) == self.booking.id
            and self.booking.gpu_uuid == state.gpu_uuid
            and self.node == state.node_id
            and self.index == state.gpu_index
            and utc(self.booking.end_at) == state.end_at
        )


def expired() -> DomainError:
    return DomainError("CONFLICT", "Idle reminder expired or changed", 409)


class IdleReclaimService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        runtime: PolicyEnforcementRuntime,
        labels: VegaTargetService,
        evidence: VegaIdleEvidence,
        transport: NoticeTransport,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.sessions, self.runtime = sessions, runtime
        self.labels, self.evidence, self.transport = labels, evidence, transport
        self.clock = clock or (lambda: datetime.now(UTC))
        self.available_since = self.clock()
        self.delivery = NotificationService(sessions, runtime.namespace, [], clock=self.clock)

    def candidates(self) -> tuple[str, ...]:
        with self.sessions() as db:
            transaction_budget(db, 200, 1000, 2000)
            return IdleReclaimRepository(db).active(self.clock())

    def _window(self, repo: IdleReclaimRepository, identifier: str) -> Window | None:
        row = repo.locked(identifier)
        now = self.clock()
        if (
            row is None
            or row.status not in ("confirmed", "active")
            or not utc(row.start_at) <= now < utc(row.end_at)
        ):
            return None
        policy = idle_reclaim_in_transaction(repo.db, self.runtime, now)
        if policy is None:
            return None
        selection, activated, rule = policy
        if utc(row.start_at) < activated:
            return None
        version = repo.bookings.history_version(row.id)
        label = self.labels.label_in_transaction(repo.db, GpuTargetQuery(gpu_uuid=row.gpu_uuid))
        if version is None or label is None or label.gpu_uuid != row.gpu_uuid:
            return None
        source = next(
            (n.coverage_schedule for n in self.runtime.nodes if n.node_id == label.node_id), None
        )
        if not source:
            return None
        return Window(
            row, version, selection, rule, label.node_id, label.index, source.calendar.timezone
        )

    def _target(self, db: Session, window: Window) -> ExternalSubject | None:
        try:
            self.delivery.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=UUID(window.booking.owner_id),
                    permission="reservation.release_own",
                    scope=AccessScope(type="global", id="*"),
                ),
            )
            return self.delivery.target(db, window.booking.owner_id)
        except DomainError as error:
            if error.status in {403, 404, 409}:
                return None
            raise

    def tick(self, identifier: str) -> None:
        # Commit the claim before transport. A crash or uncertain send cannot
        # authorize a release, and the same claim is never sent twice.
        with self.sessions.begin() as db:
            transaction_budget(db, 250, 1500, 4000)
            repo = IdleReclaimRepository(db)
            window = self._window(repo, identifier)
            if not window:
                return
            notice = self._advance(repo, window)
        if not notice:
            return
        try:
            receipt = self.transport.send(
                target=notice.target,
                notice_id=notice.notice_id,
                node_id=notice.node_id,
                gpu_index=notice.gpu_index,
                end_at=notice.end_at,
                timezone=notice.timezone,
                observation_seconds=notice.rules.observation_seconds,
                grace_seconds=notice.rules.grace_seconds,
            )
        except NotificationDeliveryError:
            self._delivered(notice, None)
            raise
        self._delivered(notice, receipt)

    def _delivered(self, notice: IdleNotice, receipt: TransportReceipt | None) -> None:
        with self.sessions.begin() as db:
            transaction_budget(db, 250, 1200, 3000)
            repo = IdleReclaimRepository(db)
            window = self._window(repo, str(notice.reservation_id))
            if not window or not window.matches(notice):
                return
            last = repo.last(window.booking.id)
            if not last or last[1] != notice:
                return
            now = self.clock()
            if (
                receipt is None
                or not notice.started <= now < notice.started + timedelta(seconds=60)
                or self._target(db, window) != notice.target
            ):
                repo.record(notice.model_copy(update={"phase": "failed"}), now)
                return
            repo.record(
                notice.model_copy(
                    update={
                        "phase": "delivered",
                        "receipt": receipt,
                        "deadline": now + timedelta(seconds=notice.rules.grace_seconds),
                    }
                ),
                now,
            )

    def _advance(self, repo: IdleReclaimRepository, w: Window) -> IdleNotice | None:
        row = w.booking
        now = self.clock()
        last = repo.last(row.id)
        since = max(utc(row.start_at), utc(row.updated_at))
        if last:
            at, state = last
            if at > now:
                return None
            if w.matches(state) and state.phase in {"delivered", "extended"}:
                if not state.deadline or not state.receipt or now < state.deadline:
                    return None
                # Do not act on old prompts after an outage.
                if (
                    state.started < self.available_since
                    or now - state.deadline > timedelta(minutes=2)
                    or self._target(repo.db, w) != state.target
                ):
                    repo.record(state.model_copy(update={"phase": "reset"}), now)
                    return None
                current = self._continuous(repo.db, state)
                if current is None:
                    repo.record(state.model_copy(update={"phase": "reset"}), now)
                elif current.observed_at >= state.deadline:
                    self._finish(repo, w, state, current, automatic=True)
                return None
            since = max(since, at)
        duration = timedelta(seconds=w.rule.observation_seconds)
        if now - since < duration or now + timedelta(seconds=w.rule.grace_seconds) >= utc(
            row.end_at
        ):
            return None
        sample = self.evidence.read_in_transaction(
            repo.db,
            node_id=w.node,
            gpu_uuid=row.gpu_uuid,
            since=max(since, now - duration - timedelta(minutes=2)),
            now=now,
        )
        if (
            not sample
            or sample.idle_since < since
            or sample.observed_at - sample.idle_since < duration
            or sample.node_id != w.node
            or sample.gpu_uuid != row.gpu_uuid
        ):
            return None
        target = self._target(repo.db, w)
        if not target:
            return None
        notice = IdleNotice(
            notice_id=uuid4(),
            reservation_id=UUID(row.id),
            owner_id=UUID(row.owner_id),
            version=w.version,
            selection=w.selection,
            rules=w.rule,
            node_id=w.node,
            gpu_index=w.index,
            gpu_uuid=row.gpu_uuid,
            timezone=w.timezone,
            end_at=utc(row.end_at),
            started=now,
            target=target,
            evidence=sample,
        )
        repo.record(notice, now)
        return notice

    def _continuous(self, db: Session, state: IdleNotice) -> IdleEvidence | None:
        old = state.evidence
        sample = self.evidence.read_in_transaction(
            db,
            node_id=state.node_id,
            gpu_uuid=state.gpu_uuid,
            since=old.observed_at - timedelta(minutes=2),
            now=self.clock(),
            lock=True,
        )
        if (
            sample
            and sample.node_id == state.node_id
            and sample.gpu_uuid == state.gpu_uuid
            and sample.agent_id == old.agent_id
            and sample.first_seq <= old.last_seq <= sample.last_seq
            and sample.idle_since <= old.observed_at <= sample.observed_at
        ):
            return sample
        return None

    def _finish(
        self,
        repo: IdleReclaimRepository,
        w: Window,
        state: IdleNotice,
        sample: IdleEvidence,
        *,
        automatic: bool,
    ) -> None:
        now = self.clock()
        if (
            now >= state.end_at
            or not state.deadline
            or (now >= state.deadline) != automatic
            or now - sample.observed_at >= self.evidence.freshness
        ):
            raise expired()
        row = w.booking
        actor = IDLE_ACTOR if automatic else row.owner_id
        repo.record(
            state.model_copy(
                update={"phase": "automatic" if automatic else "released", "checked": sample}
            ),
            now,
            actor=actor,
        )
        previous = row.status
        row.status = "completed"
        row.updated_at = now
        record_reduction(
            repo.db,
            row,
            w.version,
            previous,
            now,
            state.end_at,
            None,
            actor=actor,
            request_id="idle-" + str(state.notice_id),
            cause_id=state.notice_id,
            reason="Idle reservation grace expired"
            if automatic
            else "Owner released from Slack idle reminder",
            idle=True,
        )

    def respond(
        self,
        *,
        subject: ExternalSubject,
        notice_id: UUID,
        receipt: TransportReceipt,
        choice: Literal["keep", "extend", "release"],
    ) -> str:
        with self.sessions.begin() as db:
            transaction_budget(db, 200, 1000, 1700)
            repo = IdleReclaimRepository(db)
            identifier = repo.reservation_for(notice_id)
            if not identifier:
                raise expired()
            w = self._window(repo, identifier)
            last = repo.last(identifier)
            if not w or not last:
                raise expired()
            at, state = last
            if (
                state.notice_id != notice_id
                or not w.matches(state)
                or state.target != subject
                or state.receipt != receipt
                or state.phase not in {"delivered", "extended"}
                or not state.deadline
                or self._target(db, w) != subject
            ):
                raise expired()
            now = self.clock()
            if not at <= now < min(state.deadline, state.end_at):
                raise expired()
            label = f"{state.node_id} · GPU {state.gpu_index}"
            if choice == "keep":
                repo.record(
                    state.model_copy(update={"phase": "kept"}), now, actor=w.booking.owner_id
                )
                return label + " 预约已保留，空闲时间从现在重新计算。"
            if choice == "extend" and state.phase == "delivered":
                deadline = state.deadline + timedelta(seconds=state.rules.grace_seconds)
                repo.record(
                    state.model_copy(update={"phase": "extended", "deadline": deadline}),
                    now,
                    actor=w.booking.owner_id,
                )
                return (
                    label
                    + f" 宽限已增加 {state.rules.grace_seconds // 60} 分钟，不超过预约结束时间。"
                )
            if choice == "release":
                sample = self._continuous(db, state)
                if sample is None:
                    raise expired()
                self._finish(repo, w, state, sample, automatic=False)
                return label + " 预约已释放，未停止任何程序。"
            raise expired()
