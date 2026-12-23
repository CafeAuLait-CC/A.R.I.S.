"""One append-only trail per reservation. Serialize transitions on the reservation row."""

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessContract, ExternalSubject
from aris.core.audit import AuditEntry
from aris.core.notifications.schemas import TransportReceipt
from aris.core.time import utc
from aris.modules.nova.idle_history import IDLE_ACTOR
from aris.modules.nova.models import Reservation
from aris.modules.nova.policy_schemas import IdleReclaimRules
from aris.modules.nova.repo import ReservationRepository
from aris.modules.vega.idle_evidence import IdleEvidence

ACTION = "reservation.idle_notice"
Phase = Literal[
    "sending", "failed", "delivered", "extended", "kept", "reset", "released", "automatic"
]


class IdleNotice(AccessContract):
    notice_id: UUID
    reservation_id: UUID
    version: int = Field(ge=1)
    owner_id: UUID
    selection: UUID
    rules: IdleReclaimRules
    node_id: str
    gpu_index: int
    gpu_uuid: str
    timezone: str
    end_at: AwareDatetime
    started: AwareDatetime
    target: ExternalSubject
    evidence: IdleEvidence
    receipt: TransportReceipt | None = None
    deadline: AwareDatetime | None = None
    phase: Phase = "sending"
    checked: IdleEvidence | None = None


class IdleReclaimRepository:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.bookings = ReservationRepository(db)

    def active(self, now: datetime) -> tuple[str, ...]:
        return tuple(
            self.db.scalars(
                select(Reservation.id)
                .where(
                    Reservation.status.in_(("confirmed", "active")),
                    Reservation.start_at <= now,
                    Reservation.end_at > now,
                )
                .order_by(Reservation.end_at, Reservation.id)
                .limit(1024)
            )
        )

    def locked(self, identifier: str) -> Reservation | None:
        ref = self.bookings.reference(identifier)
        if ref is None:
            return None
        self.bookings.lock_target(ref[1])
        row = self.bookings.lock_reservation(identifier)
        return row if row and (row.owner_id, row.gpu_uuid) == ref else None

    def reservation_for(self, notice: UUID) -> str | None:
        return self.db.scalar(
            select(AuditEntry.target).where(
                AuditEntry.id == str(notice),
                AuditEntry.action == ACTION,
                AuditEntry.actor == IDLE_ACTOR,
            )
        )

    def last(self, identifier: str) -> tuple[datetime, IdleNotice] | None:
        entry = self.db.scalar(
            select(AuditEntry)
            .where(AuditEntry.action == ACTION, AuditEntry.target == identifier)
            .order_by(AuditEntry.recorded_at.desc())
            .limit(1)
        )
        if not entry:
            return None
        state = IdleNotice.model_validate_json(str(entry.changes["notice"]))
        if str(state.reservation_id) != identifier or str(state.notice_id) != entry.request_id:
            raise ValueError("Idle notice reference mismatch")
        return utc(entry.recorded_at), state

    def record(self, state: IdleNotice, now: datetime, *, actor: str = IDLE_ACTOR) -> None:
        previous = self.last(str(state.reservation_id))
        if previous:
            now = max(now, previous[0] + timedelta(microseconds=1))
        self.db.add(
            AuditEntry(
                id=str(state.notice_id if state.phase == "sending" else uuid4()),
                action=ACTION,
                target=str(state.reservation_id),
                actor=actor,
                recorded_at=now,
                request_id=str(state.notice_id),
                changes={"phase": state.phase, "notice": state.model_dump_json()},
            )
        )
        self.db.flush()
