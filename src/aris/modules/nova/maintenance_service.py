"""Administrator-maintained calendars shared by every reservation adapter."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessRequest, AccessScope, ExternalUserLookup, UserPrincipal
from aris.core.access.service import AccessService
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.core.time import utc
from aris.modules.nova.availability_schemas import MaintenanceCoverage
from aris.modules.nova.maintenance_repo import MaintenanceCalendarRepository
from aris.modules.nova.maintenance_schemas import (
    MAINTENANCE_PERMISSION,
    MAX_CALENDAR_GPUS,
    MaintenanceCalendarView,
    MaintenanceDeviceView,
    PublishMaintenanceCalendar,
    StoredMaintenanceCalendar,
    initial_maintenance_reference,
)
from aris.modules.nova.repo import ReservationRepository
from aris.modules.vega.target_schemas import GpuLabelQuery, NodeGpuInventoryQuery
from aris.modules.vega.target_service import VegaTargetService


def require_current_calendar_write(session: Session) -> None:
    if (
        session.get_bind().dialect.name == "postgresql"
        and session.scalar(text("SHOW transaction_isolation")) != "read committed"
    ):
        raise DomainError(
            "NOT_EVALUATED", "Current maintenance decisions require READ COMMITTED", 503
        )


class MaintenanceCalendarReader:
    def __init__(
        self, namespace: IdentityNamespace, *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.namespace = namespace
        self.clock = clock or (lambda: datetime.now(UTC))

    def snapshot_in_transaction(
        self, db: Session, gpu_uuid: str, node_id: str
    ) -> MaintenanceCoverage | None:
        value = MaintenanceCalendarRepository(db).current(self.namespace, gpu_uuid)
        if value is not None and (
            value.node_id != node_id or value.published_at > utc(self.clock())
        ):
            raise DomainError(
                "NOT_EVALUATED", "Maintenance belongs to a different node assignment", 503
            )
        return value.snapshot if value is not None else None


class MaintenanceCalendarService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        namespace: IdentityNamespace,
        targets: VegaTargetService,
        node_ids: tuple[str, ...],
        initial: Sequence[MaintenanceCoverage],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not 1 <= len(node_ids) <= 8 or len(set(node_ids)) != len(node_ids):
            raise ValueError("Maintenance administration requires explicit nodes")
        self.sessions, self.namespace, self.targets = sessions, namespace, targets
        self.node_ids, self.initial = tuple(sorted(node_ids)), {v.gpu_uuid: v for v in initial}
        if len(self.initial) != len(initial):
            raise ValueError("Initial maintenance requires unique GPUs")
        self.clock = clock or (lambda: datetime.now(UTC))
        self.access = AccessService(sessions)

    def require_in_transaction(self, db: Session, actor: ActorContext, node_id: str) -> None:
        if node_id not in self.node_ids:
            raise DomainError(
                "PERMISSION_DENIED", "Maintenance node is outside this workspace", 403
            )
        self.access.require_in_transaction(
            db,
            AccessRequest(
                user_id=actor.actor_id,
                permission=MAINTENANCE_PERMISSION,
                scope=AccessScope(type="node", id=node_id),
            ),
        )
        self.access.require_in_transaction(
            db,
            AccessRequest(
                user_id=actor.actor_id,
                permission="identity.manage",
                scope=AccessScope(type="global", id="*"),
            ),
        )
        if (
            self.access.external_target_in_transaction(
                db,
                ExternalUserLookup(
                    user_id=actor.actor_id,
                    provider=self.namespace.provider,
                    namespace=self.namespace.namespace,
                ),
            )
            is None
        ):
            raise DomainError("PERMISSION_DENIED", "Maintenance workspace differs", 403)

    def _inventory(self, db: Session, node_id: str) -> tuple[str, ...]:
        fact = self.targets.node_inventory_in_transaction(
            db, NodeGpuInventoryQuery(node_id=node_id)
        )
        if fact is None or not fact.gpu_uuids or len(fact.gpu_uuids) > MAX_CALENDAR_GPUS:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Maintenance inventory is unavailable", 503)
        return fact.gpu_uuids

    def view_in_transaction(
        self, db: Session, actor: ActorContext, node_id: str
    ) -> MaintenanceCalendarView:
        self.require_in_transaction(db, actor, node_id)
        ids = self._inventory(db, node_id)
        labels = {
            v.gpu_uuid: v
            for v in self.targets.labels_in_transaction(db, GpuLabelQuery(gpu_uuids=ids))
        }
        if set(labels) != set(ids) or any(v.node_id != node_id for v in labels.values()):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Maintenance device labels changed", 503)
        repo = MaintenanceCalendarRepository(db)
        devices = []
        for id in ids:
            stored = repo.current(self.namespace, id)
            if stored is not None and (
                stored.node_id != node_id or stored.published_at > utc(self.clock())
            ):
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Maintenance identity or clock changed", 503
                )
            seed = self.initial.get(id)
            devices.append(
                MaintenanceDeviceView(
                    gpu_uuid=id,
                    index=labels[id].index,
                    model=labels[id].model,
                    reference=stored.reference
                    if stored
                    else initial_maintenance_reference(self.namespace, id, seed),
                    source="saved" if stored else "configuration" if seed else "unknown",
                    snapshot=stored.snapshot if stored else seed,
                )
            )
        self.require_in_transaction(db, actor, node_id)
        return MaintenanceCalendarView(
            node_id=node_id,
            generated_at=utc(self.clock()),
            devices=tuple(sorted(devices, key=lambda v: (v.index, v.gpu_uuid))),
            history=repo.history(self.namespace, node_id),
        )

    def publish_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: PublishMaintenanceCalendar,
    ) -> dict[str, JsonValue]:
        request = PublishMaintenanceCalendar.model_validate(request.model_dump(mode="json"))
        if execution.actor_id != principal.user_id or execution.scope != AccessScope(
            type="node", id=request.node_id
        ):
            raise DomainError("PERMISSION_DENIED", "Maintenance actor or target differs", 403)
        transaction_budget(db, 1000, 3000, 12000)
        require_current_calendar_write(db)
        with transaction_savepoint(db):
            self.require_in_transaction(db, execution, request.node_id)
            ids = tuple(sorted(t.gpu_uuid for t in request.targets))
            if self._inventory(db, request.node_id) != ids:
                raise DomainError(
                    "CONFLICT", "Maintenance GPU inventory changed; read it again", 409
                )
            for id in ids:
                ReservationRepository(db).lock_target(id)
            current = self.view_in_transaction(db, execution, request.node_id)
            expected = {t.gpu_uuid: t.expected for t in request.targets}
            if any(d.reference != expected[d.gpu_uuid] for d in current.devices):
                raise DomainError("CONFLICT", "Maintenance changed; read it again", 409)
            now = utc(self.clock())
            if execution.execution_deadline is not None and now >= execution.execution_deadline:
                raise DomainError("EXECUTION_EXPIRED", "Maintenance deadline passed", 409)
            if request.coverage.end_at <= now:
                raise DomainError(
                    "VALIDATION_ERROR", "Known maintenance range must include future time", 422
                )
            repo = MaintenanceCalendarRepository(db)
            affected = 0
            for id in ids:
                previous = repo.current(self.namespace, id)
                value = StoredMaintenanceCalendar(
                    id=uuid4(),
                    namespace=self.namespace,
                    node_id=request.node_id,
                    revision=previous.revision + 1 if previous else 1,
                    previous_id=previous.id if previous else None,
                    published_by=execution.actor_id,
                    command_id=execution.command_id,
                    published_at=now,
                    snapshot=MaintenanceCoverage(
                        gpu_uuid=id, coverage=request.coverage, windows=request.windows
                    ),
                )
                repo.insert(value)
                affected += repo.affected_reservations(value)
            db.flush()
            # Recheck after any database wait before retaining final success evidence.
            self.require_in_transaction(db, execution, request.node_id)
            if self._inventory(db, request.node_id) != ids:
                raise DomainError("CONFLICT", "Maintenance inventory changed during save", 409)
            if (
                execution.execution_deadline is not None
                and utc(self.clock()) >= execution.execution_deadline
            ):
                raise DomainError("EXECUTION_EXPIRED", "Maintenance deadline passed", 409)
            db.add(
                AuditEntry(
                    id=str(uuid4()),
                    actor=str(execution.actor_id),
                    action="maintenance.published",
                    target=request.node_id,
                    request_id=execution.request_id,
                    recorded_at=now,
                    changes={
                        "gpus": len(ids),
                        "windows": len(request.windows),
                        "affected_reservations": affected,
                    },
                )
            )
            return {
                "node_id": request.node_id,
                "gpus": len(ids),
                "affected_reservations": affected,
                "coverage_end_at": request.coverage.end_at.isoformat(),
            }
