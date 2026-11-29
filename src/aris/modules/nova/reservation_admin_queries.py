"""Scoped administrator views and mutation boundary over public Core/Vega services."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import (
    AccessRequest,
    AccessScope,
    UserLabelQuery,
    WorkspaceMembershipQuery,
)
from aris.core.access.service import AccessService
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.scheduler.schemas import canonical
from aris.core.time import utc
from aris.modules.nova.availability_schemas import MaintenanceCoverage
from aris.modules.nova.coverage_schedule_schemas import schedule_fingerprint
from aris.modules.nova.maintenance_service import MaintenanceCalendarReader
from aris.modules.nova.reservation_admin_repo import AdministrativeReservationRepository
from aris.modules.nova.reservation_admin_schemas import (
    AdministrativeReservationItem,
    AdministrativeReservationPage,
    AdministrativeReservationQuery,
)
from aris.modules.nova.reservation_schemas import MineCursor
from aris.modules.vega.target_schemas import GpuTargetQuery, NodeGpuLabelQuery
from aris.modules.vega.target_service import VegaTargetService

GLOBAL = AccessScope(type="global", id="*")


class ReservationAdministrationBoundary:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        targets: VegaTargetService,
        node_ids: tuple[str, ...],
    ) -> None:
        if not 1 <= len(node_ids) <= 8 or len(set(node_ids)) != len(node_ids):
            raise ValueError("Reservation administration requires explicit nodes")
        self.sessions, self.namespace, self.targets, self.node_ids = (
            sessions,
            namespace,
            targets,
            node_ids,
        )
        self.access = AccessService(sessions)
        self.fingerprint = schedule_fingerprint(
            "reservation_administration_boundary",
            canonical({"namespace": namespace.model_dump(), "nodes": sorted(node_ids)}),
        )

    def in_workspace(self, db: Session, user_id: UUID) -> bool:
        return bool(self.member_ids(db, (user_id,)))

    def member_ids(self, db: Session, user_ids: tuple[UUID, ...]) -> tuple[UUID, ...]:
        return self.access.member_ids_in_transaction(
            db,
            WorkspaceMembershipQuery(
                provider=self.namespace.provider,
                namespace=self.namespace.namespace,
                user_ids=user_ids,
            ),
        )

    def require_actor(self, db: Session, actor: ActorContext) -> None:
        self.access.require_in_transaction(
            db, AccessRequest(user_id=actor.actor_id, permission="identity.manage", scope=GLOBAL)
        )
        if not self.in_workspace(db, actor.actor_id):
            raise DomainError("PERMISSION_DENIED", "Reservation workspace differs", 403)

    def require_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        owner_id: str,
        gpu_uuid: str,
        expected_fingerprint: str | None,
    ) -> None:
        if expected_fingerprint != self.fingerprint:
            raise DomainError("CONFLICT", "Administrative scope changed; read it again", 409)
        if (
            db.get_bind().dialect.name == "postgresql"
            and db.scalar(text("SHOW transaction_isolation")) != "read committed"
        ):
            raise DomainError(
                "NOT_EVALUATED", "Current reservation administration requires READ COMMITTED", 503
            )
        self.require_actor(db, execution)
        label = self.targets.label_in_transaction(db, GpuTargetQuery(gpu_uuid=gpu_uuid))
        if (
            label is None
            or label.node_id not in self.node_ids
            or not self.in_workspace(db, UUID(owner_id))
        ):
            raise DomainError(
                "PERMISSION_DENIED", "Reservation is outside the configured workspace", 403
            )


class AdministrativeReservationQueries:
    def __init__(
        self,
        boundary: ReservationAdministrationBoundary,
        initial: Sequence[MaintenanceCoverage] = (),
        *,
        persistent_maintenance: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.boundary, self.sessions = boundary, boundary.sessions
        self.clock = clock or (lambda: datetime.now(UTC))
        self.initial = {v.gpu_uuid: v for v in initial}
        self.calendars = (
            MaintenanceCalendarReader(boundary.namespace, clock=self.clock)
            if persistent_maintenance
            else None
        )

    def require_reader(self, db: Session, actor: ActorContext, node_id: str) -> None:
        self.boundary.require_actor(db, actor)
        self.boundary.access.require_in_transaction(
            db,
            AccessRequest(user_id=actor.actor_id, permission="reservation.view_all", scope=GLOBAL),
        )
        if node_id not in self.boundary.node_ids:
            raise DomainError(
                "PERMISSION_DENIED", "Reservation node is outside this workspace", 403
            )

    def page_in_transaction(
        self, db: Session, actor: ActorContext, query: AdministrativeReservationQuery
    ) -> AdministrativeReservationPage:
        query = AdministrativeReservationQuery.model_validate(query.model_dump(mode="json"))
        self.require_reader(db, actor, query.node_id)
        catalog = self.boundary.targets.node_labels_in_transaction(
            db, NodeGpuLabelQuery(node_id=query.node_id)
        )
        if catalog.truncated:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Reservation device catalog exceeds read budget", 503
            )
        devices = {v.gpu_uuid: v for v in catalog.labels}
        if any(v.node_id != query.node_id for v in devices.values()):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Reservation device scope changed", 503)
        now = utc(self.clock())
        raw = AdministrativeReservationRepository(db).page(tuple(devices), query, now)
        candidate = raw[: query.limit]
        members = set(self.boundary.member_ids(db, tuple({id for id, _ in candidate})))
        own = {id: id in members for id, _ in candidate}
        labels = {
            v.user_id: v.display_name
            for v in self.boundary.access.labels_in_transaction(
                db, UserLabelQuery(user_ids=tuple(id for id, present in own.items() if present))
            )
        }
        permissions = {}
        for operation in ("cancel", "release"):
            try:
                self.boundary.access.require_in_transaction(
                    db,
                    AccessRequest(
                        user_id=actor.actor_id,
                        permission="reservation." + operation + "_any",
                        scope=GLOBAL,
                    ),
                )
                permissions[operation] = True
            except DomainError as error:
                if error.code != "PERMISSION_DENIED":
                    raise
                permissions[operation] = False
        snapshots = {}
        for _, row in candidate:
            if row.gpu_uuid not in snapshots:
                saved = (
                    self.calendars.snapshot_in_transaction(db, row.gpu_uuid, query.node_id)
                    if self.calendars
                    else None
                )
                snapshots[row.gpu_uuid] = saved or self.initial.get(row.gpu_uuid)
        items = []
        for owner, row in candidate:
            if not own[owner]:
                continue
            if owner not in labels:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Reservation member label is unavailable", 503
                )
            snapshot = snapshots[row.gpu_uuid]
            conflict = None
            if snapshot is not None:
                if any(
                    w.start_at < row.end_at and w.end_at > row.start_at for w in snapshot.windows
                ):
                    conflict = True
                elif (
                    snapshot.coverage.start_at <= row.start_at
                    and snapshot.coverage.end_at >= row.end_at
                ):
                    conflict = False
            items.append(
                AdministrativeReservationItem(
                    owner_id=owner,
                    owner_name=labels[owner],
                    reservation=row,
                    device=devices[row.gpu_uuid],
                    can_cancel=permissions["cancel"]
                    and row.status == "confirmed"
                    and now < row.start_at,
                    can_release=permissions["release"]
                    and row.status in {"confirmed", "active"}
                    and row.start_at <= now < row.end_at,
                    maintenance_conflict=conflict,
                )
            )
        self.require_reader(db, actor, query.node_id)
        return AdministrativeReservationPage(
            node_id=query.node_id,
            boundary_fingerprint=self.boundary.fingerprint,
            generated_at=now,
            items=tuple(items),
            next_cursor=MineCursor(
                created_at=candidate[-1][1].created_at, reservation_id=candidate[-1][1].id
            )
            if len(raw) > query.limit and candidate
            else None,
        )
