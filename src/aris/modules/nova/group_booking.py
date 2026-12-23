"""One explicit owner decision for a single reviewed set of GPU targets."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, model_validator
from sqlalchemy.orm import Session

from aris.core.access.schemas import (
    AccessContract,
    AccessRequest,
    AccessScope,
    ExternalSubject,
    UserPrincipal,
)
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.modules.nova.availability_schemas import AvailabilityQuery
from aris.modules.nova.repo import ReservationRepository
from aris.modules.nova.reservation_schemas import CreateReservation
from aris.modules.nova.reservation_service import ReservationService, atomic_reservation_write
from aris.modules.vega.target_schemas import GpuInventoryLabel, GpuTargetQuery, NodeGpuLabelQuery
from aris.modules.vega.target_service import VegaTargetService


class GroupRequest(AccessContract):
    gpu_uuids: tuple[str, ...] = Field(min_length=1, max_length=8)
    start_at: Literal["now"] | AwareDatetime
    duration_minutes: int = Field(strict=True, ge=1, le=366 * 1440)
    purpose: str = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def valid(self) -> "GroupRequest":
        if (
            len(set(self.gpu_uuids)) != len(self.gpu_uuids)
            or any(not key.strip() or len(key) > 128 for key in self.gpu_uuids)
            or not self.purpose.strip()
            or not self.purpose.isprintable()
        ):
            raise ValueError("Provide distinct GPUs and a readable purpose")
        if self.start_at != "now":
            try:
                self.window(self.start_at)
            except OverflowError:
                raise ValueError("Invalid date") from None
        return self

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        start = now if self.start_at == "now" else self.start_at.astimezone(UTC)
        return start, start + timedelta(minutes=self.duration_minutes)


class GroupPreview(AccessContract):
    request: GroupRequest
    devices: tuple[GpuInventoryLabel, ...]
    generated_at: AwareDatetime
    unavailable: tuple[str, ...]

    @model_validator(mode="after")
    def targets(self) -> "GroupPreview":
        if tuple(d.gpu_uuid for d in self.devices) != self.request.gpu_uuids or len(
            {(d.node_id, d.index) for d in self.devices}
        ) != len(self.devices):
            raise ValueError("Device labels differ from the requested group")
        return self


class DirectOrder(AccessContract):
    sent_at: AwareDatetime
    selection: Literal["indices", "whole_node"]


class GroupDecision(AccessContract):
    order: DirectOrder | None = Field(default=None, exclude_if=lambda v: v is None)
    preview: GroupPreview
    subject: ExternalSubject
    run_id: UUID
    confirm: bool = Field(strict=True)


class GroupBookingCommand(DatabaseCommand):
    # Private registration only. The Slack adapter derives every field from a
    # server preview and either a verified explicit DM order or its signed button.
    definition = CommandDefinition(
        name="reservation.create_group", required_permission="reservation.create"
    )

    def __init__(self, service: ReservationService, labels: VegaTargetService) -> None:
        self.service, self.labels = service, labels

    def _label(self, db: Session, gpu: str) -> GpuInventoryLabel:
        label = self.labels.label_in_transaction(db, GpuTargetQuery(gpu_uuid=gpu))
        if not label or label.gpu_uuid != gpu:
            raise DomainError("NOT_FOUND", "GPU label unavailable", 404)
        return label

    def _owner(self, db: Session, subject: ExternalSubject) -> UUID:
        owner = self.service.access.resolve_external_in_transaction(db, subject)
        if not owner:
            raise DomainError("PERMISSION_DENIED", "Unknown reservation owner", 403)
        return owner.user_id

    def preview(self, actor: ExternalCommandActor, request: GroupRequest) -> GroupPreview:
        with self.service.sessions() as db:
            transaction_budget(db, 200, 1500, 6000)
            owner = self._owner(db, actor.subject)
            now = self.service._now()
            start, end = request.window(now)
            devices = []
            unavailable = []
            for gpu in request.gpu_uuids:
                scope = self.service.target_scope(db, gpu)
                check = AccessRequest(user_id=owner, permission="reservation.create", scope=scope)
                self.service.access.require_in_transaction(db, check)
                label = self._label(db, gpu)
                result = self.service.availability._assess_in_transaction(
                    db,
                    AvailabilityQuery(gpu_uuid=gpu, start_at=start, end_at=end),
                    actor_id=owner,
                    immediate_at=now if request.start_at == "now" else None,
                )
                if (
                    label.node_id != scope.id
                    or not result.resource
                    or result.resource.node_id != scope.id
                ):
                    raise DomainError("CONFLICT", "GPU target changed", 409)
                self.service.access.require_in_transaction(db, check)
                devices.append(label)
                if result.code != "AVAILABLE":
                    unavailable.append(f"{label.node_id} GPU {label.index}: {result.reason}")
            if owner != self._owner(db, actor.subject):
                raise DomainError("PERMISSION_DENIED", "Owner changed", 403)
            return GroupPreview(
                request=request,
                devices=tuple(devices),
                generated_at=now,
                unavailable=tuple(unavailable),
            )

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return GroupDecision.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        first = GroupDecision.model_validate(parameters).preview.devices[0]
        return self.service.target_scope(session, first.gpu_uuid)

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        transaction_budget(session, 800, 4000, 25000)
        decision = GroupDecision.model_validate(parameters)
        preview = decision.preview
        owner = self._owner(session, decision.subject)
        if owner != execution.actor_id or owner != principal.user_id:
            raise DomainError("PERMISSION_DENIED", "Reservation owner changed", 403)
        if not decision.confirm:
            return {"status": "dismissed"}
        try:
            return self._book(session, execution, preview, decision.subject, decision.order)
        except DomainError as error:
            # The group savepoint has rolled back. Persist the decision outcome
            # so a replay cannot book later if the conflict happens to clear.
            if error.status not in {403, 404, 409, 422, 503}:
                raise
            return {
                "status": "rejected",
                "code": error.code,
                "reason": error.message
                if error.message
                in {"NOTICE_TOO_SHORT", "Booking preview expired", "GPU selection is ambiguous"}
                else "",
            }

    def _book(
        self,
        session: Session,
        execution: CommandExecution,
        preview: GroupPreview,
        subject: ExternalSubject,
        order: DirectOrder | None,
    ) -> dict[str, JsonValue]:
        owner = execution.actor_id
        request = preview.request
        with atomic_reservation_write(session):
            repo = ReservationRepository(session)
            for gpu in sorted(request.gpu_uuids):
                repo.lock_target(gpu)
            now = self.service._now()
            if (
                preview.unavailable
                or not preview.generated_at <= now < preview.generated_at + timedelta(minutes=5)
            ):
                raise DomainError("CONFLICT", "Booking preview expired", 409)
            if order:
                if not order.sent_at - timedelta(
                    seconds=5
                ) <= preview.generated_at or now >= order.sent_at + timedelta(minutes=5):
                    raise DomainError("CONFLICT", "Booking preview expired", 409)
                if order.selection == "whole_node":
                    page = self.labels.node_labels_in_transaction(
                        session, NodeGpuLabelQuery(node_id=preview.devices[0].node_id)
                    )
                    if page.truncated or set(page.labels) != set(preview.devices):
                        raise DomainError("CONFLICT", "GPU selection is ambiguous", 409)
            start, end = request.window(now)
            ids: list[JsonValue] = []
            for device in preview.devices:
                if self._label(session, device.gpu_uuid) != device:
                    raise DomainError("CONFLICT", "GPU changed", 409)
                scope = AccessScope(type="node", id=device.node_id)
                created = self.service._create(
                    session,
                    execution.model_copy(update={"scope": scope}),
                    CreateReservation(
                        gpu_uuid=device.gpu_uuid,
                        start_at=start,
                        end_at=end,
                        purpose=request.purpose,
                    ),
                    immediate_at=now if request.start_at == "now" else None,
                )
                ids.append(str(created.reservation.id))
            if owner != self._owner(session, subject):
                raise DomainError("PERMISSION_DENIED", "Reservation owner changed", 403)
            if self.service._now() >= min(now + timedelta(seconds=30), end):
                raise DomainError("CONFLICT", "Booking took too long", 409)
            return {
                "status": "booked",
                "ids": ids,
                "start_at": start.isoformat(),
                "end_at": end.isoformat(),
            }
