"""Nova-owned node reservation paging, with the actual immutable history version."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.nova.reservation_admin_schemas import AdministrativeReservationQuery
from aris.modules.nova.reservation_schemas import ReservationView
from aris.modules.nova.schemas import BLOCKING_STATUSES


class AdministrativeReservationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def page(
        self, ids: tuple[str, ...], query: AdministrativeReservationQuery, now: datetime
    ) -> tuple[tuple[UUID, ReservationView], ...]:
        version = (
            select(func.max(ReservationEvent.version))
            .where(ReservationEvent.reservation_id == Reservation.id)
            .correlate(Reservation)
            .scalar_subquery()
        )
        statement = select(Reservation, version).where(Reservation.gpu_uuid.in_(ids))
        if query.upcoming_only:
            statement = statement.where(
                Reservation.end_at > now, Reservation.status.in_(BLOCKING_STATUSES)
            )
        if query.cursor is not None:
            c = query.cursor
            statement = statement.where(
                or_(
                    Reservation.created_at < c.created_at,
                    and_(
                        Reservation.created_at == c.created_at,
                        Reservation.id < str(c.reservation_id),
                    ),
                )
            )
        rows = self.session.execute(
            statement.order_by(Reservation.created_at.desc(), Reservation.id.desc()).limit(
                query.limit + 1
            )
        ).all()
        if any(version is None for _, version in rows):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Reservation history is missing", 503)
        return tuple(
            (
                UUID(row.owner_id),
                ReservationView(
                    id=row.id,
                    gpu_uuid=row.gpu_uuid,
                    start_at=utc(row.start_at),
                    end_at=utc(row.end_at),
                    status=row.status,
                    purpose=row.purpose,
                    policy_version=row.policy_version,
                    created_at=utc(row.created_at),
                    updated_at=utc(row.updated_at),
                    version=version,
                ),
            )
            for row, version in rows
        )
