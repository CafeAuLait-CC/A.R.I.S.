from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.audit import AuditEntry
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.time import utc
from aris.modules.nova.availability import AvailabilityService
from aris.modules.nova.availability_schemas import AvailabilityQuery, AvailabilityResult
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.nova.owner_concurrency import require_owner_concurrency
from aris.modules.nova.quota_admission import FormalQuotaAdmissionService
from aris.modules.nova.repo import ReservationRepository
from aris.modules.nova.reservation_schemas import (
    CancelReservation,
    CreatedReservation,
    CreateReservation,
    CreationEvidence,
    MineCursor,
    MineQuery,
    MineResult,
    OwnerReservationChange,
    OwnerReservationChangePreview,
    OwnerReservationPreviewQuery,
    ReleasedReservation,
    ReleaseReservation,
    ReservationView,
    ShortenedReservation,
    ShortenReservation,
    UpcomingCursor,
)
from aris.modules.vega.target_schemas import GpuTargetQuery


@contextmanager
def atomic_reservation_write(session: Session) -> Iterator[None]:
    try:
        with transaction_savepoint(session):
            yield
    except DBAPIError as error:
        sqlstate = getattr(error.orig, "sqlstate", None)
        constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        if sqlstate == "23P01" and constraint == "ex_reservation_gpu_interval":
            raise DomainError("CONFLICT", "RESERVATION_OVERLAP", 409) from None
        if sqlstate in {"40P01", "40001"}:
            raise DomainError(
                "RETRYABLE_CONFLICT", "Retry the complete command with the same key", 503
            ) from None
        raise


class ReservationService:
    """Internal self-service actions; no application adapter is enabled by default."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        availability: AvailabilityService,
        *,
        clock: Callable[[], datetime] | None = None,
        quota_admission: FormalQuotaAdmissionService | None = None,
    ) -> None:
        self.sessions, self.availability = sessions, availability
        self.clock = clock or availability.clock
        self.access = AccessService(sessions)
        self.quota_admission = quota_admission
        if quota_admission is not None and availability.rules != quota_admission.runtime.rules:
            raise ValueError("Reservation and formal policy rules must match")

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("reservation clock requires a timezone")
        return utc(now)

    def target_scope(self, session: Session, gpu_uuid: str) -> AccessScope:
        with session.no_autoflush:
            fact = self.availability.targets.gpu_in_transaction(
                session, GpuTargetQuery(gpu_uuid=gpu_uuid)
            )
        if fact is None:
            raise DomainError("NOT_FOUND", "Reservation target is unknown", 404)
        if fact.gpu_uuid != gpu_uuid:
            raise DomainError("INTERNAL_ERROR", "Resource target contract differs", 500)
        return AccessScope(type="node", id=fact.node_id)

    def _authorize(
        self, session: Session, execution: CommandExecution, gpu_uuid: str
    ) -> UserPrincipal:
        scope = self.target_scope(session, gpu_uuid)
        if scope != execution.scope:
            raise DomainError("PERMISSION_DENIED", "Reservation target scope differs", 403)
        return self.access.require_in_transaction(
            session,
            AccessRequest(
                user_id=execution.actor_id,
                permission="reservation.create",
                scope=scope,
            ),
        )

    @staticmethod
    def _require_available(assessment: AvailabilityResult, scope: AccessScope) -> None:
        if assessment.resource is not None and assessment.resource.node_id != scope.id:
            raise DomainError("PERMISSION_DENIED", "Reservation target scope differs", 403)
        if assessment.code == "AVAILABLE":
            return
        status = {
            "CONFLICT": 409,
            "STALE_DATA": 409,
            "POLICY_REJECTED": 409,
            "NOT_EVALUATED": 503,
            "NOT_FOUND": 404,
        }[assessment.code]
        raise DomainError(assessment.code, assessment.reason, status)

    def create_in_transaction(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: CreateReservation,
    ) -> CreatedReservation:
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reservation actor differs", 403)
        with atomic_reservation_write(session):
            return self._create(session, execution, request)

    def _create(
        self,
        session: Session,
        execution: CommandExecution,
        request: CreateReservation,
        *,
        immediate_at: datetime | None = None,
    ) -> CreatedReservation:
        repo = ReservationRepository(session)
        self.availability.require_current_write(session)
        repo.lock_target(request.gpu_uuid)
        self._authorize(session, execution, request.gpu_uuid)
        query = AvailabilityQuery(
            gpu_uuid=request.gpu_uuid, start_at=request.start_at, end_at=request.end_at
        )
        first = (
            self.availability.assess_in_transaction(session, query, actor_id=execution.actor_id)
            if immediate_at is None
            else self.availability._assess_in_transaction(
                session, query, actor_id=execution.actor_id, immediate_at=immediate_at
            )
        )
        self._require_available(first, execution.scope)
        require_owner_concurrency(
            repo,
            execution.actor_id,
            query,
            first.rules_snapshot.max_concurrent_gpus if first.rules_snapshot else None,
            first.generated_at,
        )
        quota = (
            self.quota_admission.begin_in_transaction(
                session,
                ActorContext(actor_id=execution.actor_id, request_id=execution.request_id),
                execution.scope.id,
                query,
            )
            if self.quota_admission is not None
            else None
        )
        reservation_id = str(uuid4())
        reservation = Reservation(
            id=reservation_id,
            owner_id=str(execution.actor_id),
            gpu_uuid=request.gpu_uuid,
            start_at=request.start_at,
            end_at=request.end_at,
            status="confirmed",
            purpose=request.purpose,
            policy_version=None,
            created_at=first.generated_at,
            updated_at=first.generated_at,
        )
        repo.add(reservation)
        session.flush()
        # INSERT/exclusion checks can wait for a noncooperating writer. Check
        # current authority and facts again before appending success evidence.
        self._authorize(session, execution, request.gpu_uuid)
        final = self.availability._assess_in_transaction(
            session,
            query,
            exclude_reservation_id=reservation_id,
            actor_id=execution.actor_id,
            immediate_at=immediate_at,
        )
        self._require_available(final, execution.scope)
        owner_limit = require_owner_concurrency(
            repo,
            execution.actor_id,
            query,
            final.rules_snapshot.max_concurrent_gpus if final.rules_snapshot else None,
            final.generated_at,
            exclude_id=reservation_id,
        )
        assert final.resource is not None
        maintenance = self.availability.maintenance_snapshot_in_transaction(
            session, request.gpu_uuid, final.resource.node_id
        )
        if maintenance is None or final.rules_fingerprint is None:
            raise DomainError("NOT_EVALUATED", "Decision configuration changed", 503)
        maintenance_fingerprint = maintenance.fingerprint
        quota_proof = (
            self.quota_admission.finish_in_transaction(session, quota, rules=final.rules_snapshot)
            if self.quota_admission is not None
            else None
        )
        policy_version = str(quota_proof.source_id) if quota_proof is not None else None
        reservation.policy_version = policy_version
        reservation.updated_at = final.generated_at
        view = ReservationView(
            id=reservation_id,
            gpu_uuid=request.gpu_uuid,
            start_at=request.start_at,
            end_at=request.end_at,
            status="confirmed",
            purpose=request.purpose,
            policy_version=policy_version,
            created_at=first.generated_at,
            updated_at=final.generated_at,
            version=1,
        )
        try:
            evidence = CreationEvidence(
                reservation=view,
                assessment_scope="basic_window",
                command_id=execution.command_id,
                request_id=execution.request_id,
                assessment=final,
                maintenance_snapshot=maintenance,
                maintenance_fingerprint=maintenance_fingerprint,
                owner_concurrency=owner_limit,
                quota_admission=quota_proof,
            )
        except ValidationError:
            raise DomainError(
                "INTERNAL_ERROR", "Creation decision evidence is inconsistent", 500
            ) from None
        repo.append_event(
            ReservationEvent(
                id=str(uuid4()),
                reservation_id=reservation_id,
                version=1,
                event_type="reservation.created",
                actor=str(execution.actor_id),
                occurred_at=final.generated_at,
                payload=evidence.model_dump(mode="json"),
            )
        )
        event_id = str(uuid4())
        session.add(
            DomainEvent(
                event_id=event_id,
                event_type="reservation.created",
                event_version=1,
                aggregate_type="reservation",
                aggregate_id=reservation_id,
                aggregate_version=1,
                occurred_at=final.generated_at,
                recorded_at=final.generated_at,
                actor=str(execution.actor_id),
                correlation_id=execution.request_id,
                causation_id=str(execution.command_id),
                payload={
                    "reservation_id": reservation_id,
                    "owner_id": str(execution.actor_id),
                    "administrative": False,
                    "gpu_uuid": request.gpu_uuid,
                    "start_at": request.start_at.isoformat(),
                    "end_at": request.end_at.isoformat(),
                    "assessment_scope": "basic_window",
                    "rules_fingerprint": final.rules_fingerprint,
                    "maintenance_fingerprint": maintenance_fingerprint,
                },
            )
        )
        session.flush()
        session.add(OutboxEntry(event_id=event_id, created_at=final.generated_at))
        session.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action="reservation.created",
                target=reservation_id,
                request_id=execution.request_id,
                recorded_at=final.generated_at,
                changes={
                    "command_id": str(execution.command_id),
                    "gpu_uuid": request.gpu_uuid,
                    "node_id": execution.scope.id,
                    "status": "confirmed",
                    "start_at": request.start_at.isoformat(),
                    "end_at": request.end_at.isoformat(),
                    "rules_fingerprint": final.rules_fingerprint,
                },
            )
        )
        session.flush()
        return CreatedReservation(
            reservation=view,
            rules_fingerprint=final.rules_fingerprint,
            maintenance_fingerprint=maintenance_fingerprint,
        )

    def mine(self, actor: ActorContext, query: MineQuery) -> MineResult:
        with self.sessions() as session:
            return self.mine_in_transaction(session, actor, query)

    def mine_in_transaction(
        self, session: Session, actor: ActorContext, query: MineQuery
    ) -> MineResult:
        with session.no_autoflush:
            self.access.require_in_transaction(
                session,
                AccessRequest(
                    user_id=actor.actor_id,
                    permission="reservation.mine",
                    scope=AccessScope(type="global", id="*"),
                ),
            )
            records = ReservationRepository(session).mine(
                str(actor.actor_id), query, as_of=self._now() if query.upcoming_only else None
            )
        page = records[: query.limit]
        cursor: MineCursor | UpcomingCursor | None = None
        if len(records) > query.limit:
            last = page[-1]
            if query.by_start:
                cursor = UpcomingCursor(start_at=last.start_at, reservation_id=last.id)
            else:
                cursor = MineCursor(created_at=last.created_at, reservation_id=last.id)
        return MineResult(reservations=page, next_cursor=cursor)

    def owned(self, actor: ActorContext, reservation_id: UUID) -> ReservationView:
        with self.sessions() as session:
            return self.owned_in_transaction(session, actor, reservation_id)

    def owned_in_transaction(
        self, session: Session, actor: ActorContext, reservation_id: UUID
    ) -> ReservationView:
        with session.no_autoflush:
            self.access.require_in_transaction(
                session,
                AccessRequest(
                    user_id=actor.actor_id,
                    permission="reservation.mine",
                    scope=AccessScope(type="global", id="*"),
                ),
            )
            view = ReservationRepository(session).owned_view(
                str(actor.actor_id), str(reservation_id)
            )
        if view is None:
            raise DomainError("NOT_FOUND", "Reservation is not available", 404)
        return view

    def preview_owner_change_in_transaction(
        self, session: Session, actor: ActorContext, query: OwnerReservationPreviewQuery
    ) -> OwnerReservationChangePreview:
        """Read an owner proposal, without a command, confirmation or mutation.

        Execution always rechecks the original Nova command's full authority
        and state. A preview neither locks the resource nor reserves consent.
        """
        query = OwnerReservationPreviewQuery.model_validate(query.model_dump(mode="json"))
        view = self.owned_in_transaction(session, actor, query.reservation_id)
        self.access.require_in_transaction(
            session,
            AccessRequest(
                user_id=actor.actor_id,
                permission="reservation.cancel_own"
                if query.operation == "cancel"
                else "reservation.release_own",
                scope=AccessScope(type="global", id="*"),
            ),
        )
        now = self._now()
        if view.version is None:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Reservation history is missing", 503)
        if query.operation == "shorten":
            assert query.new_end_at is not None
            self.require_shorten_access(session, actor.actor_id)
            self._check_shortening(view.status, view.start_at, view.end_at, now, query.new_end_at)
            return OwnerReservationChangePreview(
                operation="shorten",
                reservation=view,
                command="reservation.shorten",
                parameters=ShortenReservation(
                    reservation_id=view.id,
                    expected_version=view.version,
                    reason="Shortened by owner via Aris proposal.",
                    new_end_at=query.new_end_at,
                ),
                generated_at=now,
            )
        if query.operation == "cancel":
            if view.status != "confirmed" or now >= view.start_at:
                raise DomainError("CONFLICT", "RESERVATION_NOT_CANCELLABLE", 409)
        elif view.status not in {"confirmed", "active"} or now < view.start_at:
            raise DomainError("CONFLICT", "RESERVATION_NOT_RELEASABLE", 409)
        return OwnerReservationChangePreview(
            operation=query.operation,
            reservation=view,
            command="reservation.cancel" if query.operation == "cancel" else "reservation.release",
            parameters=OwnerReservationChange(
                reservation_id=view.id,
                expected_version=view.version,
                reason="Owner-requested cancellation via Aris proposal."
                if query.operation == "cancel"
                else "Owner-requested release via Aris proposal.",
            ),
            generated_at=now,
        )

    def _cancel_authority_and_time(
        self, session: Session, execution: CommandExecution, row: Reservation
    ) -> datetime:
        global_scope = AccessScope(type="global", id="*")
        if execution.scope != global_scope:
            raise DomainError("PERMISSION_DENIED", "Cancellation scope differs", 403)
        self.access.require_in_transaction(
            session,
            AccessRequest(
                user_id=execution.actor_id, permission="reservation.cancel_own", scope=global_scope
            ),
        )
        now = self._now()
        if now >= utc(row.start_at):
            raise DomainError("CONFLICT", "RESERVATION_ALREADY_STARTED", 409)
        return now

    def cancel_in_transaction(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: CancelReservation,
    ) -> ReservationView:
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reservation actor differs", 403)
        with atomic_reservation_write(session):
            repo = ReservationRepository(session)
            reference = repo.reference(str(request.reservation_id))
            if reference is None or reference[0] != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "Reservation is not available", 404)
            repo.lock_target(reference[1])
            row = repo.lock_reservation(str(request.reservation_id))
            if row is None or row.owner_id != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "Reservation is not available", 404)
            if row.gpu_uuid != reference[1]:
                raise DomainError(
                    "RETRYABLE_CONFLICT", "Reservation target changed; retry command", 503
                )
            now = self._cancel_authority_and_time(session, execution, row)
            version = repo.history_version(row.id)
            if version is None:
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Reservation history is missing", 503)
            if request.expected_version != version:
                raise DomainError("CONFLICT", "RESERVATION_VERSION_CHANGED", 409)
            if row.status != "confirmed":
                raise DomainError("CONFLICT", "RESERVATION_NOT_CANCELLABLE", 409)
            row.status, row.updated_at = "cancelled", now
            session.flush()
            now = self._cancel_authority_and_time(session, execution, row)
            row.updated_at = now
            view = ReservationView(
                id=row.id,
                gpu_uuid=row.gpu_uuid,
                start_at=utc(row.start_at),
                end_at=utc(row.end_at),
                status=row.status,
                purpose=row.purpose,
                policy_version=row.policy_version,
                created_at=utc(row.created_at),
                updated_at=now,
                version=version + 1,
            )
            repo.append_event(
                ReservationEvent(
                    id=str(uuid4()),
                    reservation_id=row.id,
                    version=version + 1,
                    event_type="reservation.cancelled",
                    actor=str(execution.actor_id),
                    occurred_at=now,
                    payload={
                        "previous_status": "confirmed",
                        "reservation": view.model_dump(mode="json"),
                        "reason": request.reason,
                        "command_id": str(execution.command_id),
                        "request_id": execution.request_id,
                    },
                )
            )
            event_id = str(uuid4())
            session.add(
                DomainEvent(
                    event_id=event_id,
                    event_type="reservation.cancelled",
                    event_version=1,
                    aggregate_type="reservation",
                    aggregate_id=row.id,
                    aggregate_version=version + 1,
                    occurred_at=now,
                    recorded_at=now,
                    actor=str(execution.actor_id),
                    correlation_id=execution.request_id,
                    causation_id=str(execution.command_id),
                    payload={
                        "reservation_id": row.id,
                        "owner_id": row.owner_id,
                        "administrative": False,
                        "gpu_uuid": row.gpu_uuid,
                        "previous_status": "confirmed",
                        "status": "cancelled",
                        "version": version + 1,
                    },
                )
            )
            session.flush()
            session.add(OutboxEntry(event_id=event_id, created_at=now))
            session.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(execution.actor_id),
                    action="reservation.cancelled",
                    target=row.id,
                    request_id=execution.request_id,
                    recorded_at=now,
                    changes={
                        "command_id": str(execution.command_id),
                        "previous_status": "confirmed",
                        "status": "cancelled",
                        "version": version + 1,
                        "reason": request.reason,
                    },
                )
            )
            session.flush()
            return view

    def require_shorten_access(self, session: Session, owner: UUID) -> None:
        # Both before and after start, in addition to release_own.
        for permission in ("reservation.mine", "reservation.cancel_own"):
            self.access.require_in_transaction(
                session,
                AccessRequest(
                    user_id=owner, permission=permission, scope=AccessScope(type="global", id="*")
                ),
            )

    @staticmethod
    def _check_shortening(
        status: str, start: datetime, end: datetime, now: datetime, target: datetime
    ) -> None:
        if status not in {"confirmed", "active"} or not max(utc(start), now) < target < utc(end):
            raise DomainError("CONFLICT", "RESERVATION_NOT_SHORTENABLE", 409)

    def _release_authority_and_time(
        self, session: Session, execution: CommandExecution, row: Reservation
    ) -> datetime:
        self._release_scope_access(session, execution)
        now = self._now()
        if now < utc(row.start_at):
            raise DomainError("CONFLICT", "RESERVATION_NOT_STARTED", 409)
        return now

    def release_in_transaction(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: ReleaseReservation,
    ) -> ReleasedReservation:
        result = self._reduce_window(session, execution, principal, request)
        assert isinstance(result, ReleasedReservation)
        return result

    def shorten_in_transaction(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: ShortenReservation,
    ) -> ShortenedReservation:
        result = self._reduce_window(session, execution, principal, request)
        assert isinstance(result, ShortenedReservation)
        return result

    def _reduce_window(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: ReleaseReservation | ShortenReservation,
    ) -> ReleasedReservation | ShortenedReservation:
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reservation actor differs", 403)
        with atomic_reservation_write(session):
            repo = ReservationRepository(session)
            self._release_scope_access(session, execution)
            reference = repo.reference(str(request.reservation_id))
            if reference is None or reference[0] != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "Reservation is not available", 404)
            repo.lock_target(reference[1])
            row = repo.lock_reservation(str(request.reservation_id))
            if row is None or row.owner_id != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "Reservation is not available", 404)
            if row.gpu_uuid != reference[1]:
                raise DomainError(
                    "RETRYABLE_CONFLICT", "Reservation target changed; retry command", 503
                )
            old_end = utc(row.end_at)
            target = request.new_end_at if isinstance(request, ShortenReservation) else None

            def check(current: Reservation) -> datetime:
                if target is None:
                    return self._release_authority_and_time(session, execution, current)
                self._release_scope_access(session, execution)
                self.require_shorten_access(session, execution.actor_id)
                checked = self._now()
                self._check_shortening(current.status, current.start_at, old_end, checked, target)
                return checked

            now = check(row)
            version = repo.history_version(row.id)
            if version is None:
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Reservation history is missing", 503)
            if request.expected_version != version:
                raise DomainError("CONFLICT", "RESERVATION_VERSION_CHANGED", 409)
            if row.status not in {"confirmed", "active"}:
                raise DomainError("CONFLICT", "RESERVATION_NOT_RELEASABLE", 409)
            previous = row.status
            if target is None:
                row.status = "completed"
            else:
                row.end_at = target
            row.updated_at = now
            session.flush()
            now = check(row)
            row.updated_at = now
            return record_reduction(
                session,
                row,
                version,
                previous,
                now,
                old_end,
                target,
                actor=str(execution.actor_id),
                request_id=execution.request_id,
                cause_id=execution.command_id,
                reason=request.reason,
            )

    def _release_scope_access(self, session: Session, execution: CommandExecution) -> None:
        scope = AccessScope(type="global", id="*")
        if execution.scope != scope:
            raise DomainError("PERMISSION_DENIED", "Release scope differs", 403)
        self.access.require_in_transaction(
            session,
            AccessRequest(
                user_id=execution.actor_id, permission="reservation.release_own", scope=scope
            ),
        )


def record_reduction(
    session: Session,
    row: Reservation,
    version: int,
    previous: str,
    now: datetime,
    old_end: datetime,
    target: datetime | None,
    *,
    actor: str,
    request_id: str,
    cause_id: UUID,
    reason: str,
    idle: bool = False,
) -> ReleasedReservation | ShortenedReservation:
    """Record an already authorized and locked reduction, including its actual cause."""
    cause = {"idle_notice_id" if idle else "command_id": str(cause_id)}
    event_type = "reservation.released" if target is None else "reservation.shortened"
    timing = (
        {
            "released_at": now.isoformat(),
            "effective_end_at": min(now, old_end).isoformat(),
        }
        if target is None
        else {"previous_end_at": old_end.isoformat(), "end_at": target.isoformat()}
    )
    view = ReservationView(
        id=row.id,
        gpu_uuid=row.gpu_uuid,
        start_at=utc(row.start_at),
        end_at=utc(row.end_at),
        status=row.status,
        purpose=row.purpose,
        policy_version=row.policy_version,
        created_at=utc(row.created_at),
        updated_at=now,
        version=version + 1,
    )
    ReservationRepository(session).append_event(
        ReservationEvent(
            id=str(uuid4()),
            reservation_id=row.id,
            version=version + 1,
            event_type=event_type,
            actor=actor,
            occurred_at=now,
            payload={
                "previous_status": previous,
                "reservation": view.model_dump(mode="json"),
                "reason": reason,
                **cause,
                "request_id": request_id,
                **timing,
            },
        )
    )
    event_id = str(uuid4())
    session.add(
        DomainEvent(
            event_id=event_id,
            event_type=event_type,
            event_version=1,
            aggregate_type="reservation",
            aggregate_id=row.id,
            aggregate_version=version + 1,
            occurred_at=now,
            recorded_at=now,
            actor=actor,
            correlation_id=request_id,
            causation_id=str(cause_id),
            payload={
                "reservation_id": row.id,
                "owner_id": row.owner_id,
                "administrative": False,
                **(cause if idle else {}),
                "gpu_uuid": row.gpu_uuid,
                "version": version + 1,
                "previous_status": previous,
                "status": row.status,
                **timing,
            },
        )
    )
    session.flush()
    session.add(OutboxEntry(event_id=event_id, created_at=now))
    session.add(
        AuditEntry(
            id=str(uuid4()),
            actor=actor,
            action=event_type,
            target=row.id,
            request_id=request_id,
            recorded_at=now,
            changes={
                **cause,
                "version": version + 1,
                "previous_status": previous,
                "status": row.status,
                "reason": reason,
                **timing,
            },
        )
    )
    session.flush()
    if target is not None:
        return ShortenedReservation(reservation=view, previous_end_at=old_end)
    return ReleasedReservation(
        reservation=view, released_at=now, effective_end_at=min(now, old_end)
    )
