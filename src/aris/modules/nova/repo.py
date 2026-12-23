import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select, text, true
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.selectable import ScalarSelect

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.nova.availability_schemas import (
    CONFLICT_PREVIEW_LIMIT,
    AvailabilityWindow,
    ConflictSummary,
)
from aris.modules.nova.models import Reservation, ReservationEvent
from aris.modules.nova.reservation_schemas import MineQuery, ReservationView, UpcomingCursor
from aris.modules.nova.schemas import BLOCKING_STATUSES, ReservationWindow


@dataclass(frozen=True)
class ReservationNoticeRecord:
    event_type: str
    actor: str
    occurred_at: datetime
    payload: dict[str, Any]
    owner_id: str
    gpu_uuid: str
    origin_actor: str
    origin_payload: dict[str, Any]
    origin_at: datetime


@dataclass(frozen=True)
class CalendarRow:
    gpu: str
    start: datetime
    end: datetime
    mine: bool
    own_id: str | None
    own_status: str | None
    own_version: int | None


class ReservationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def notice_record(self, reservation_id: str, version: int) -> ReservationNoticeRecord | None:
        origin = aliased(ReservationEvent)
        row = self.session.execute(
            select(
                ReservationEvent.event_type,
                ReservationEvent.actor,
                ReservationEvent.occurred_at,
                ReservationEvent.payload,
                Reservation.owner_id,
                Reservation.gpu_uuid,
                origin.actor,
                origin.payload,
                origin.occurred_at,
            )
            .join(Reservation, Reservation.id == ReservationEvent.reservation_id)
            .join(
                origin,
                and_(
                    origin.reservation_id == Reservation.id,
                    origin.version == 1,
                    origin.event_type == "reservation.created",
                ),
            )
            .where(
                ReservationEvent.reservation_id == reservation_id,
                ReservationEvent.version == version,
            )
        ).one_or_none()
        return ReservationNoticeRecord(*row) if row is not None else None

    @staticmethod
    def _reservation_version() -> ScalarSelect[int]:
        return (
            select(func.max(ReservationEvent.version))
            .where(ReservationEvent.reservation_id == Reservation.id)
            .correlate(Reservation)
            .scalar_subquery()
        )

    def calendar_bookings(
        self,
        gpu_ids: tuple[str, ...],
        owner: UUID,
        start: datetime,
        end: datetime,
        *,
        include_others: bool,
        limit: int,
    ) -> tuple[CalendarRow, ...]:
        mine = Reservation.owner_id == str(owner)
        actionable = and_(mine, Reservation.status.in_(("confirmed", "active")))
        query = select(
            Reservation.gpu_uuid,
            Reservation.start_at,
            Reservation.end_at,
            mine,
            case((actionable, Reservation.id)),
            case((actionable, Reservation.status)),
            case((actionable, self._reservation_version())),
        ).where(
            Reservation.gpu_uuid.in_(gpu_ids),
            Reservation.status.in_((*BLOCKING_STATUSES, "completed")),
            Reservation.start_at < end,
            Reservation.end_at > start,
        )
        if not include_others:
            query = query.where(mine)
        return tuple(
            CalendarRow(gpu, utc(begin), utc(finish), own, own_id, status, version)
            for gpu, begin, finish, own, own_id, status, version in self.session.execute(
                query.order_by(Reservation.start_at, Reservation.gpu_uuid, Reservation.id).limit(
                    limit
                )
            )
        )

    def overlapping(self, gpu_uuid: str, window: ReservationWindow) -> list[Reservation]:
        """Candidate conflicts; the PG constraint remains the write authority."""
        return list(
            self.session.scalars(
                select(Reservation)
                .where(
                    Reservation.gpu_uuid == gpu_uuid,
                    Reservation.status.in_(BLOCKING_STATUSES),
                    Reservation.start_at < window.end_at,
                    Reservation.end_at > window.start_at,
                )
                .order_by(Reservation.start_at, Reservation.id)
            )
        )

    def conflict_summary(
        self,
        gpu_uuid: str,
        window: ReservationWindow,
        *,
        exclude_reservation_id: str | None = None,
    ) -> ConflictSummary:
        # Count and bounded preview share one statement's MVCC snapshot.
        rows = self.session.execute(
            select(Reservation.start_at, Reservation.end_at, func.count().over())
            .where(
                Reservation.gpu_uuid == gpu_uuid,
                Reservation.status.in_(BLOCKING_STATUSES),
                Reservation.start_at < window.end_at,
                Reservation.end_at > window.start_at,
                Reservation.id != exclude_reservation_id
                if exclude_reservation_id is not None
                else true(),
            )
            .order_by(Reservation.start_at, Reservation.end_at, Reservation.id)
            .limit(CONFLICT_PREVIEW_LIMIT)
        ).all()
        total = int(rows[0][2]) if rows else 0
        windows = tuple(
            AvailabilityWindow(start_at=utc(row[0]), end_at=utc(row[1])) for row in rows
        )
        return ConflictSummary(total=total, windows=windows, truncated=total > len(windows))

    def lock_target(self, gpu_uuid: str) -> None:
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            lock_id = int.from_bytes(
                hashlib.sha256(b"aris.nova.target\x00" + gpu_uuid.encode()).digest()[:8],
                signed=True,
            )
            self.session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id}
            )
        elif dialect != "sqlite":
            raise RuntimeError("unsupported reservation database")

    def lock_owner(self, owner_id: str) -> None:
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            if self.session.scalar(text("SHOW transaction_isolation")) != "read committed":
                raise DomainError(
                    "NOT_EVALUATED", "Owner reservation limits require READ COMMITTED", 503
                )
            lock_id = int.from_bytes(
                hashlib.sha256(b"aris.nova.owner\x00" + owner_id.encode()).digest()[:8],
                signed=True,
            )
            self.session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id}
            )
        elif dialect != "sqlite":
            raise RuntimeError("unsupported reservation database")

    def owner_intervals(
        self, owner_id: str, window: ReservationWindow, *, exclude_id: str | None = None
    ) -> tuple[tuple[str, datetime, datetime], ...]:
        rows = self.session.execute(
            select(Reservation.gpu_uuid, Reservation.start_at, Reservation.end_at)
            .where(
                Reservation.owner_id == owner_id,
                Reservation.status.in_(BLOCKING_STATUSES),
                Reservation.start_at < window.end_at,
                Reservation.end_at > window.start_at,
                Reservation.id != exclude_id if exclude_id is not None else true(),
            )
            .order_by(Reservation.gpu_uuid, Reservation.start_at, Reservation.end_at)
            .limit(4097)
        ).all()
        if len(rows) > 4096:
            raise DomainError("NOT_EVALUATED", "Owner reservation interval budget exceeded", 503)
        return tuple((row[0], utc(row[1]), utc(row[2])) for row in rows)

    def add(self, reservation: Reservation) -> None:
        self.session.add(reservation)

    def append_event(self, event: ReservationEvent) -> None:
        self.session.add(event)

    def reference(self, reservation_id: str) -> tuple[str, str] | None:
        row = self.session.execute(
            select(Reservation.owner_id, Reservation.gpu_uuid).where(
                Reservation.id == reservation_id
            )
        ).one_or_none()
        return (row[0], row[1]) if row is not None else None

    def current_occupancy(
        self, gpu_uuids: tuple[str, ...], at: datetime
    ) -> dict[str, tuple[int, datetime]]:
        rows = self.session.execute(
            select(Reservation.gpu_uuid, func.count(), func.min(Reservation.end_at))
            .where(
                Reservation.gpu_uuid.in_(gpu_uuids),
                Reservation.status.in_(BLOCKING_STATUSES),
                Reservation.start_at <= at,
                Reservation.end_at > at,
            )
            .group_by(Reservation.gpu_uuid)
        )
        return {row[0]: (int(row[1]), row[2]) for row in rows}

    def lock_reservation(self, reservation_id: str) -> Reservation | None:
        return self.session.scalar(
            select(Reservation)
            .where(Reservation.id == reservation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def history_version(self, reservation_id: str) -> int | None:
        version = self.session.scalar(
            select(func.max(ReservationEvent.version)).where(
                ReservationEvent.reservation_id == reservation_id
            )
        )
        return int(version) if version is not None else None

    def creation_basis(self, reservation_id: str) -> tuple[str, dict[str, Any]] | None:
        row = self.session.execute(
            select(ReservationEvent.actor, ReservationEvent.payload).where(
                ReservationEvent.reservation_id == reservation_id,
                ReservationEvent.version == 1,
                ReservationEvent.event_type == "reservation.created",
            )
        ).one_or_none()
        return (row[0], row[1]) if row is not None else None

    def mine(
        self, owner_id: str, query: MineQuery, *, as_of: datetime | None = None
    ) -> tuple[ReservationView, ...]:
        return self._owned_views(owner_id, query=query, as_of=as_of)

    def owner_changed_since(self, owner_id: str, sent_at: datetime) -> bool:
        # A cancelled or released match must not silently redirect a queued DM
        # to a different reservation that is still upcoming.
        return (
            self.session.scalar(
                select(Reservation.id)
                .where(Reservation.owner_id == owner_id, Reservation.updated_at > sent_at)
                .limit(1)
            )
            is not None
        )

    def owned_view(self, owner_id: str, reservation_id: str) -> ReservationView | None:
        rows = self._owned_views(owner_id, reservation_id=reservation_id)
        return rows[0] if rows else None

    def _owned_views(
        self,
        owner_id: str,
        *,
        query: MineQuery | None = None,
        reservation_id: str | None = None,
        as_of: datetime | None = None,
    ) -> tuple[ReservationView, ...]:
        version = self._reservation_version()
        statement = select(
            Reservation.id,
            Reservation.gpu_uuid,
            Reservation.start_at,
            Reservation.end_at,
            Reservation.status,
            Reservation.purpose,
            Reservation.policy_version,
            Reservation.created_at,
            Reservation.updated_at,
            version.label("version"),
        ).where(Reservation.owner_id == owner_id)
        if reservation_id is not None:
            statement = statement.where(Reservation.id == reservation_id)
        if query is not None and query.upcoming_only:
            if as_of is None:
                raise ValueError("Upcoming reservations require the service's current time")
            statement = statement.where(
                Reservation.end_at > utc(as_of),
                Reservation.status.in_(("pending", "confirmed", "active", "reclaiming")),
            )
        order = (Reservation.created_at.desc(), Reservation.id.desc())
        if query is not None and query.by_start:
            order = (Reservation.start_at.asc(), Reservation.id.asc())
        cursor = query.cursor if query is not None else None
        if isinstance(cursor, UpcomingCursor):
            statement = statement.where(
                or_(
                    Reservation.start_at > cursor.start_at,
                    and_(
                        Reservation.start_at == cursor.start_at,
                        Reservation.id > str(cursor.reservation_id),
                    ),
                )
            )
        elif cursor is not None:
            statement = statement.where(
                or_(
                    Reservation.created_at < cursor.created_at,
                    and_(
                        Reservation.created_at == cursor.created_at,
                        Reservation.id < str(cursor.reservation_id),
                    ),
                )
            )
        rows = self.session.execute(
            statement.order_by(*order).limit(query.limit + 1 if query is not None else 1)
        ).mappings()
        return tuple(
            ReservationView.model_validate(
                {
                    **row,
                    **{
                        name: utc(row[name])
                        for name in ("start_at", "end_at", "created_at", "updated_at")
                    },
                }
            )
            for row in rows
        )
