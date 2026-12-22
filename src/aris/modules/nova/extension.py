from collections.abc import Callable
from datetime import datetime
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.schemas import AccessRequest, AccessScope, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.audit import AuditEntry
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.core.time import utc
from aris.modules.nova.availability import AvailabilityService
from aris.modules.nova.availability_schemas import AvailabilityQuery, AvailabilityResult
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.nova.owner_concurrency import require_owner_concurrency
from aris.modules.nova.quota_admission import FormalQuotaAdmissionService
from aris.modules.nova.repo import ReservationRepository
from aris.modules.nova.reservation_schemas import (
    CreationEvidence,
    ExtendedReservation,
    ExtendReservation,
    RescheduledReservation,
    RescheduleReservation,
    ReservationView,
)
from aris.modules.nova.reservation_service import atomic_reservation_write
from aris.modules.nova.usage_link_repo import ReservationUsageLinkRepository
from aris.modules.nova.usage_link_service import ReservationUsageLinkService
from aris.modules.vega.target_schemas import GpuTargetQuery


class ReservationExtensionService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        availability: AvailabilityService,
        *,
        clock: Callable[[], datetime] | None = None,
        quota_admission: FormalQuotaAdmissionService | None = None,
    ) -> None:
        self.sessions, self.availability = sessions, availability
        self.clock, self.access = clock or availability.clock, AccessService(sessions)
        self.quota_admission = quota_admission
        if quota_admission is not None and availability.rules != quota_admission.runtime.rules:
            raise ValueError("Reservation and formal policy rules must match")

    def _personal_access(self, session: Session, execution: CommandExecution) -> None:
        scope = AccessScope(type="global", id="*")
        if execution.scope != scope:
            raise DomainError("PERMISSION_DENIED", "Extension scope differs", 403)
        self.access.require_in_transaction(
            session,
            AccessRequest(
                user_id=execution.actor_id, permission="reservation.extend_own", scope=scope
            ),
        )

    def _node_access(
        self,
        session: Session,
        execution: CommandExecution,
        gpu_uuid: str,
        expected: AccessScope | None = None,
    ) -> AccessScope:
        with session.no_autoflush:
            fact = self.availability.targets.gpu_in_transaction(
                session, GpuTargetQuery(gpu_uuid=gpu_uuid)
            )
        if fact is None:
            raise DomainError("NOT_FOUND", "Reservation target is unknown", 404)
        if fact.gpu_uuid != gpu_uuid:
            raise DomainError("INTERNAL_ERROR", "Resource target contract differs", 500)
        scope = AccessScope(type="node", id=fact.node_id)
        if expected is not None and scope != expected:
            raise DomainError("PERMISSION_DENIED", "Extension target scope differs", 403)
        self.access.require_in_transaction(
            session,
            AccessRequest(user_id=execution.actor_id, permission="reservation.extend", scope=scope),
        )
        return scope

    def _before_end(self, old_end: datetime) -> None:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("extension clock requires a timezone")
        if utc(now) >= old_end:
            raise DomainError("CONFLICT", "RESERVATION_ALREADY_ENDED", 409)

    @staticmethod
    def _creation_basis(repo: ReservationRepository, row: Reservation) -> None:
        original = repo.creation_basis(row.id)
        if original is not None:
            actor, payload = original
            try:
                evidence = CreationEvidence.model_validate(payload)
            except ValidationError:
                evidence = None
            if evidence is not None and (
                actor == row.owner_id
                and str(evidence.reservation.id) == row.id
                and evidence.reservation.gpu_uuid == row.gpu_uuid
                and evidence.reservation.purpose == row.purpose
                and evidence.reservation.policy_version == row.policy_version
                and (
                    evidence.quota_admission is None
                    or str(evidence.quota_admission.owner_id) == row.owner_id
                )
                and (
                    evidence.owner_concurrency is None
                    or str(evidence.owner_concurrency.owner_id) == row.owner_id
                )
            ):
                if evidence.reservation.start_at != utc(
                    row.start_at
                ) or evidence.reservation.end_at > utc(row.end_at):
                    # Changed starts and reduced projections need a continuous history.
                    history = ReservationUsageLinkRepository(repo.session).history(row.id)
                    if not history:
                        raise DomainError("DEPENDENCY_UNAVAILABLE", "Missing window history", 503)
                    ReservationUsageLinkService.validated_history(history, evidence.reservation.id)
                return
        raise DomainError("DEPENDENCY_UNAVAILABLE", "Extension creation evidence is invalid", 503)

    @staticmethod
    def _assessment(
        assessment: AvailabilityResult, scope: AccessScope, start: datetime, new_end: datetime
    ) -> None:
        if assessment.resource is not None and assessment.resource.node_id != scope.id:
            raise DomainError("PERMISSION_DENIED", "Extension target scope differs", 403)
        if assessment.code != "AVAILABLE":
            status = (
                503
                if assessment.code == "NOT_EVALUATED"
                else 404
                if assessment.code == "NOT_FOUND"
                else 409
            )
            raise DomainError(assessment.code, assessment.reason, status)
        rules = assessment.rules_snapshot
        if rules is None:
            raise DomainError("NOT_EVALUATED", "RULES_UNCONFIGURED", 503)
        if (new_end - start).total_seconds() > rules.max_duration_seconds:
            raise DomainError("POLICY_REJECTED", "TOTAL_WINDOW_TOO_LONG", 409)

    def extend_in_transaction(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: ExtendReservation,
    ) -> ExtendedReservation:
        result = self._change_in_transaction(session, execution, principal, request)
        assert isinstance(result, ExtendedReservation)
        return result

    def reschedule_in_transaction(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: RescheduleReservation,
    ) -> RescheduledReservation:
        result = self._change_in_transaction(session, execution, principal, request)
        assert isinstance(result, RescheduledReservation)
        return result

    def _require_move(
        self,
        session: Session,
        execution: CommandExecution,
        scope: AccessScope,
        old_start: datetime,
        new_start: datetime,
    ) -> None:
        for permission, target in (
            ("reservation.mine", execution.scope),
            ("reservation.cancel_own", execution.scope),
            ("reservation.create", scope),
        ):
            self.access.require_in_transaction(
                session,
                AccessRequest(user_id=execution.actor_id, permission=permission, scope=target),
            )
        self._before_start(old_start, new_start)

    def _before_start(self, old_start: datetime, new_start: datetime) -> None:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("reschedule clock requires a timezone")
        if utc(now) >= min(old_start, new_start):
            raise DomainError("CONFLICT", "RESERVATION_ALREADY_STARTED", 409)

    def _change_in_transaction(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: ExtendReservation | RescheduleReservation,
    ) -> ExtendedReservation | RescheduledReservation:
        if principal.user_id != execution.actor_id:
            raise DomainError("PERMISSION_DENIED", "Reservation actor differs", 403)
        with atomic_reservation_write(session):
            self._personal_access(session, execution)
            repo = ReservationRepository(session)
            reference = repo.reference(str(request.reservation_id))
            if reference is None or reference[0] != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "Reservation is not available", 404)
            self.availability.require_current_write(session)
            repo.lock_target(reference[1])
            row = repo.lock_reservation(str(request.reservation_id))
            if row is None or row.owner_id != str(execution.actor_id):
                raise DomainError("NOT_FOUND", "Reservation is not available", 404)
            if row.gpu_uuid != reference[1]:
                raise DomainError(
                    "RETRYABLE_CONFLICT", "Reservation target changed; retry command", 503
                )
            self._personal_access(session, execution)
            version = repo.history_version(row.id)
            if version is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Extension policy basis is unavailable", 503
                )
            self._creation_basis(repo, row)
            if version != request.expected_version:
                raise DomainError("CONFLICT", "RESERVATION_VERSION_CHANGED", 409)
            if row.status not in {"confirmed", "active"}:
                raise DomainError("CONFLICT", "RESERVATION_NOT_EXTENDABLE", 409)
            old_start, old_end = utc(row.start_at), utc(row.end_at)
            moving = isinstance(request, RescheduleReservation)
            start = (
                request.new_start_at if isinstance(request, RescheduleReservation) else old_start
            )
            if moving:
                if row.status != "confirmed" or start == old_start:
                    raise DomainError("CONFLICT", "RESERVATION_NOT_MOVABLE", 409)
                self._before_start(old_start, start)
            elif request.new_end_at <= old_end:
                raise DomainError("VALIDATION_ERROR", "Extension must increase the end time", 422)
            self._before_end(old_end)
            scope = self._node_access(session, execution, row.gpu_uuid)
            query = AvailabilityQuery(
                gpu_uuid=row.gpu_uuid,
                start_at=start if moving else old_end,
                end_at=request.new_end_at,
            )
            if moving:
                self._require_move(session, execution, scope, old_start, start)
                first = self.availability._assess_in_transaction(
                    session, query, exclude_reservation_id=row.id, actor_id=execution.actor_id
                )
            else:
                first = self.availability.assess_in_transaction(
                    session, query, actor_id=execution.actor_id
                )
            self._assessment(first, scope, start, request.new_end_at)
            require_owner_concurrency(
                repo,
                execution.actor_id,
                query,
                first.rules_snapshot.max_concurrent_gpus if first.rules_snapshot else None,
                first.generated_at,
                exclude_id=row.id,
            )
            quota = (
                self.quota_admission.begin_in_transaction(
                    session,
                    ActorContext(actor_id=execution.actor_id, request_id=execution.request_id),
                    scope.id,
                    query,
                )
                if self.quota_admission is not None
                else None
            )
            if moving:
                row.start_at = start
            row.end_at, row.updated_at = request.new_end_at, first.generated_at
            session.flush()
            self._personal_access(session, execution)
            self._before_end(old_end)
            self._node_access(session, execution, row.gpu_uuid, expected=scope)
            if moving:
                self._require_move(session, execution, scope, old_start, start)
            final = self.availability._assess_in_transaction(
                session, query, exclude_reservation_id=row.id, actor_id=execution.actor_id
            )
            self._assessment(final, scope, start, request.new_end_at)
            owner_limit = require_owner_concurrency(
                repo,
                execution.actor_id,
                query,
                final.rules_snapshot.max_concurrent_gpus if final.rules_snapshot else None,
                final.generated_at,
                exclude_id=row.id,
            )
            self._before_end(old_end)
            assert final.resource is not None
            maintenance = self.availability.maintenance_snapshot_in_transaction(
                session, row.gpu_uuid, final.resource.node_id
            )
            if maintenance is None or final.rules_fingerprint is None:
                raise DomainError("NOT_EVALUATED", "Decision configuration changed", 503)
            maintenance_json = maintenance.model_dump(mode="json")
            maintenance_hash = maintenance.fingerprint
            quota_proof = (
                self.quota_admission.finish_in_transaction(
                    session, quota, rules=final.rules_snapshot
                )
                if self.quota_admission is not None
                else None
            )
            row.updated_at = final.generated_at
            view = ReservationView(
                id=row.id,
                gpu_uuid=row.gpu_uuid,
                start_at=utc(row.start_at),
                end_at=request.new_end_at,
                status=row.status,
                purpose=row.purpose,
                policy_version=row.policy_version,
                created_at=utc(row.created_at),
                updated_at=final.generated_at,
                version=version + 1,
            )
            event_type = "reservation.rescheduled" if moving else "reservation.extended"
            change = {
                **(
                    {"previous_start_at": old_start.isoformat(), "start_at": start.isoformat()}
                    if moving
                    else {}
                ),
                "previous_end_at": old_end.isoformat(),
                "end_at": request.new_end_at.isoformat(),
                "node_id": scope.id,
                "version": version + 1,
                "rules_fingerprint": final.rules_fingerprint,
                "maintenance_fingerprint": maintenance_hash,
            }
            repo.append_event(
                ReservationEvent(
                    id=str(uuid4()),
                    reservation_id=row.id,
                    version=version + 1,
                    event_type=event_type,
                    actor=str(execution.actor_id),
                    occurred_at=final.generated_at,
                    payload={
                        "assessment_scope": "replacement_window" if moving else "extension_delta",
                        "reservation": view.model_dump(mode="json"),
                        "command_id": str(execution.command_id),
                        "request_id": execution.request_id,
                        "reason": request.reason,
                        "assessment": final.model_dump(mode="json"),
                        "maintenance_snapshot": maintenance_json,
                        **(
                            {"owner_concurrency": owner_limit.model_dump(mode="json")}
                            if owner_limit is not None
                            else {}
                        ),
                        **(
                            {"quota_admission": quota_proof.model_dump(mode="json")}
                            if quota_proof is not None
                            else {}
                        ),
                        **change,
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
                    occurred_at=final.generated_at,
                    recorded_at=final.generated_at,
                    actor=str(execution.actor_id),
                    correlation_id=execution.request_id,
                    causation_id=str(execution.command_id),
                    payload={
                        "reservation_id": row.id,
                        "owner_id": row.owner_id,
                        "administrative": False,
                        "gpu_uuid": row.gpu_uuid,
                        **change,
                    },
                )
            )
            session.flush()
            session.add(OutboxEntry(event_id=event_id, created_at=final.generated_at))
            session.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(execution.actor_id),
                    action=event_type,
                    target=row.id,
                    request_id=execution.request_id,
                    recorded_at=final.generated_at,
                    changes={
                        "command_id": str(execution.command_id),
                        "reason": request.reason,
                        **change,
                    },
                )
            )
            session.flush()
            if moving:
                self._before_start(old_start, start)
                return RescheduledReservation(
                    reservation=view,
                    previous_start_at=old_start,
                    previous_end_at=old_end,
                    rules_fingerprint=final.rules_fingerprint,
                    maintenance_fingerprint=maintenance_hash,
                )
            return ExtendedReservation(
                reservation=view,
                previous_end_at=old_end,
                rules_fingerprint=final.rules_fingerprint,
                maintenance_fingerprint=maintenance_hash,
            )
