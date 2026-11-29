"""Private bounded maintenance queries and writes in the caller's transaction."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.contracts import DomainError
from aris.core.scheduler.schemas import canonical
from aris.core.time import utc
from aris.modules.nova.maintenance_models import MaintenanceCalendarRow
from aris.modules.nova.maintenance_schemas import MaintenanceHistoryItem, StoredMaintenanceCalendar
from aris.modules.nova.models import Reservation
from aris.modules.nova.schemas import BLOCKING_STATUSES


def maintenance_namespace(namespace: IdentityNamespace) -> str:
    return canonical(namespace.model_dump())


class MaintenanceCalendarRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def current(
        self, namespace: IdentityNamespace, gpu_uuid: str
    ) -> StoredMaintenanceCalendar | None:
        row = MaintenanceCalendarRow
        value = (
            self.session.execute(
                select(*row.__table__.c)
                .where(row.namespace == maintenance_namespace(namespace), row.gpu_uuid == gpu_uuid)
                .order_by(row.revision.desc())
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        if value is None:
            return None
        try:
            raw = value["canonical_calendar"]
            if len(raw.encode()) > 65536:
                raise ValueError("Maintenance exceeds read budget")
            result = StoredMaintenanceCalendar.model_validate_json(raw)
            if (
                canonical(result.model_dump(mode="json")) != raw
                or result.namespace != namespace
                or result.snapshot.gpu_uuid != gpu_uuid
                or any(
                    value[key] != expected
                    for key, expected in {
                        "id": str(result.id),
                        "namespace": maintenance_namespace(result.namespace),
                        "node_id": result.node_id,
                        "revision": result.revision,
                        "previous_id": str(result.previous_id) if result.previous_id else None,
                        "published_by": str(result.published_by),
                        "command_id": str(result.command_id),
                        "fingerprint": result.fingerprint,
                    }.items()
                )
                or utc(value["published_at"]) != result.published_at
            ):
                raise ValueError("Maintenance metadata differs")
            return result
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored maintenance is inconsistent", 503
            ) from None

    def insert(self, value: StoredMaintenanceCalendar) -> None:
        self.session.add(
            MaintenanceCalendarRow(
                id=str(value.id),
                namespace=maintenance_namespace(value.namespace),
                node_id=value.node_id,
                gpu_uuid=value.snapshot.gpu_uuid,
                revision=value.revision,
                previous_id=str(value.previous_id) if value.previous_id else None,
                published_by=str(value.published_by),
                command_id=str(value.command_id),
                published_at=value.published_at,
                fingerprint=value.fingerprint,
                canonical_calendar=canonical(value.model_dump(mode="json")),
            )
        )

    def history(
        self, namespace: IdentityNamespace, node_id: str
    ) -> tuple[MaintenanceHistoryItem, ...]:
        row = MaintenanceCalendarRow
        return tuple(
            MaintenanceHistoryItem(command_id=id, published_at=utc(at), gpu_count=count)
            for id, at, count in self.session.execute(
                select(row.command_id, row.published_at, func.count())
                .where(row.namespace == maintenance_namespace(namespace), row.node_id == node_id)
                .group_by(row.command_id, row.published_at)
                .order_by(row.published_at.desc(), row.command_id.desc())
                .limit(10)
            )
        )

    def affected_reservations(self, value: StoredMaintenanceCalendar) -> int:
        snapshot = value.snapshot
        if not snapshot.windows:
            return 0
        from sqlalchemy import or_

        return int(
            self.session.scalar(
                select(func.count())
                .select_from(Reservation)
                .where(
                    Reservation.gpu_uuid == snapshot.gpu_uuid,
                    Reservation.status.in_(BLOCKING_STATUSES),
                    Reservation.end_at > value.published_at,
                    or_(
                        *(
                            (Reservation.start_at < w.end_at) & (Reservation.end_at > w.start_at)
                            for w in snapshot.windows
                        )
                    ),
                )
            )
            or 0
        )
