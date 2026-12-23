"""Private owner edits. Resolve all targets under the original actor and commit together."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, JsonValue, ValidationError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract, AccessScope, ExternalSubject, UserPrincipal
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import CommandDefinition, CommandExecution
from aris.core.commands.service import DatabaseCommand
from aris.core.contracts import DomainError
from aris.modules.nova.extension import ReservationExtensionService
from aris.modules.nova.repo import ReservationRepository
from aris.modules.nova.reservation_schemas import (
    CancelReservation,
    ExtendReservation,
    MineQuery,
    ReleaseReservation,
    RescheduleReservation,
    ReservationView,
    ShortenReservation,
)
from aris.modules.nova.reservation_service import ReservationService, atomic_reservation_write
from aris.modules.vega.target_schemas import GpuInventoryLabel, GpuTargetQuery
from aris.modules.vega.target_service import VegaTargetService


class EditTarget(AccessContract):
    reservation_id: UUID | None = None
    node: str | None = None
    indices: tuple[int, ...] = Field(default=(), max_length=8)
    count: int = Field(default=1, ge=1, le=8)
    active: bool = False
    purpose: str | None = None


class EditInstruction(AccessContract):
    subject: ExternalSubject
    sent_at: AwareDatetime
    target: EditTarget
    action: Literal["cancel", "release", "extend", "shorten", "set_end", "set_start", "move"]
    minutes: int | None = Field(default=None, ge=1, le=525600)
    day: Literal["today", "tomorrow"] | date | None = None
    start: time | None = None
    end: time | None = None


def _reject(code: str) -> DomainError:
    return DomainError("CONFLICT", code, 409)


def reservation_wall_time(day: date, at: time, zone: ZoneInfo) -> datetime:
    local = datetime.combine(day, at, zone)
    result = local.astimezone(UTC)
    if local.utcoffset() != local.replace(fold=1).utcoffset() or result.astimezone(zone) != local:
        raise _reject("INVALID_TIME")
    return result


class GroupChangeCommand(DatabaseCommand):
    definition = CommandDefinition(
        name="reservation.change_group", required_permission="reservation.mine"
    )

    def __init__(self, service: ReservationService, labels: VegaTargetService) -> None:
        self.service, self.labels = service, labels
        self.extension = ReservationExtensionService(
            service.sessions,
            service.availability,
            clock=service.clock,
            quota_admission=service.quota_admission,
        )

    def normalize(self, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return EditInstruction.model_validate(parameters).model_dump(mode="json")

    def authorization_scope(
        self, session: Session, parameters: dict[str, JsonValue]
    ) -> AccessScope:
        return AccessScope(type="global", id="*")

    def _matches(
        self, db: Session, owner: UUID, req: EditInstruction
    ) -> list[tuple[ReservationView, GpuInventoryLabel]]:
        repo = ReservationRepository(db)
        target = req.target
        rows = repo.mine(str(owner), MineQuery(limit=50, upcoming_only=True), as_of=req.sent_at)
        if len(rows) > 50:
            raise _reject("AMBIGUOUS")
        matches = []
        for row in rows:
            if target.reservation_id and row.id != target.reservation_id:
                continue
            if target.purpose and row.purpose.casefold() != target.purpose:
                continue
            if target.active and row.start_at > req.sent_at:
                continue
            label = self.labels.label_in_transaction(db, GpuTargetQuery(gpu_uuid=row.gpu_uuid))
            if not label or label.gpu_uuid != row.gpu_uuid:
                raise _reject("CHANGED")
            if target.node and label.node_id != target.node:
                continue
            if target.indices and label.index not in target.indices:
                continue
            matches.append((row, label))
        if not matches:
            raise _reject("NO_MATCH")
        if (
            len(matches) != target.count
            or len({g.node_id for _, g in matches}) != 1
            or len({g.index for _, g in matches}) != target.count
            or (target.indices and set(target.indices) != {g.index for _, g in matches})
        ):
            raise _reject("AMBIGUOUS")
        return sorted(matches, key=lambda pair: pair[0].gpu_uuid)

    def _change(
        self,
        db: Session,
        ctx: CommandExecution,
        user: UserPrincipal,
        req: EditInstruction,
        row: ReservationView,
        zone: ZoneInfo,
    ) -> tuple[str, datetime, datetime]:
        now = self.service._now()
        if (
            not row.version
            or row.updated_at > req.sent_at
            or row.end_at <= now
            or row.status not in ("active", "confirmed")
        ):
            raise _reject("CHANGED")
        if (row.start_at <= req.sent_at) != (row.start_at <= now):
            raise _reject("CHANGED")
        base: dict[str, Any] = dict(
            reservation_id=row.id,
            expected_version=row.version,
            reason="Explicit owner request in Slack DM",
        )
        if req.action in ("cancel", "release"):
            if row.start_at > now:
                if req.action == "release":
                    raise _reject("NOT_STARTED")
                self.service.cancel_in_transaction(db, ctx, user, CancelReservation(**base))
                return "cancelled", row.start_at, row.end_at
            released = self.service.release_in_transaction(
                db, ctx, user, ReleaseReservation(**base)
            )
            return "released", row.start_at, released.effective_end_at
        start, end = row.start_at, row.end_at
        if req.minutes:
            delta = timedelta(minutes=req.minutes)
            end += delta if req.action == "extend" else -delta
        else:
            day = req.sent_at.astimezone(zone).date()
            if isinstance(req.day, date):
                day = req.day
            elif req.day == "tomorrow":
                day += timedelta(days=1)
            elif req.day is None:
                day = start.astimezone(zone).date()
                if day != end.astimezone(zone).date():
                    raise _reject("INVALID_TIME")
            if req.start:
                start = reservation_wall_time(day, req.start, zone)
            if req.end:
                end = reservation_wall_time(day, req.end, zone)
        if (
            start >= end
            or end <= now
            or (req.action == "extend" and end <= row.end_at)
            or (req.action == "shorten" and end >= row.end_at)
        ):
            raise _reject("INVALID_TIME")
        if start != row.start_at:
            if min(start, row.start_at) <= now:
                raise _reject("STARTED")
            self.extension.reschedule_in_transaction(
                db, ctx, user, RescheduleReservation(**base, new_start_at=start, new_end_at=end)
            )
        elif end > row.end_at:
            self.extension.extend_in_transaction(
                db, ctx, user, ExtendReservation(**base, new_end_at=end)
            )
        elif end < row.end_at:
            self.service.shorten_in_transaction(
                db, ctx, user, ShortenReservation(**base, new_end_at=end)
            )
        else:
            raise _reject("UNCHANGED")
        return "modified", start, end

    def execute(
        self,
        session: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        parameters: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        transaction_budget(session, 800, 4000, 25000)
        req = EditInstruction.model_validate(parameters)
        owner = execution.actor_id
        actor = self.service.access.resolve_external_in_transaction(session, req.subject)
        if (
            not actor
            or actor.user_id != owner
            or principal.user_id != owner
            or actor.timezone != principal.timezone
        ):
            raise DomainError("PERMISSION_DENIED", "Reservation owner changed", 403)
        try:
            with atomic_reservation_write(session):
                now = self.service._now()
                if (
                    not req.sent_at - timedelta(seconds=5)
                    <= now
                    < req.sent_at + timedelta(minutes=5)
                ):
                    raise _reject("EXPIRED")
                zone = ZoneInfo(principal.timezone)
                repo = ReservationRepository(session)
                matches = self._matches(session, owner, req)
                for row, _ in matches:
                    repo.lock_target(row.gpu_uuid)
                if matches != self._matches(session, owner, req) or repo.owner_changed_since(
                    str(owner), req.sent_at
                ):
                    raise _reject("CHANGED")
                results: list[JsonValue] = []
                for row, label in matches:
                    state, start, end = self._change(session, execution, principal, req, row, zone)
                    results.append(
                        dict(
                            status=state,
                            node=label.node_id,
                            gpu=label.index,
                            start=start.astimezone(zone).isoformat(),
                            end=end.astimezone(zone).isoformat(),
                        )
                    )
                return {"status": "completed", "timezone": principal.timezone, "changes": results}
        except DomainError as exc:
            if exc.status not in (403, 404, 409, 422, 503):
                raise
            return {
                "status": "rejected",
                "reason": exc.message if exc.code == "CONFLICT" else exc.code,
            }
        except (OverflowError, ValidationError):
            return {"status": "rejected", "reason": "INVALID_TIME"}
