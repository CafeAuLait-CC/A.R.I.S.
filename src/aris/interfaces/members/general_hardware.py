"""Shared general hardware view without process owners or device identifiers."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import AccessContract, AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.modules.vega.disk_schemas import DiskObservation
from aris.modules.vega.resource_schemas import ResourceStatus
from aris.modules.vega.service import VegaService


class GeneralGpu(AccessContract):
    index: int
    name: str
    state: Literal["idle", "busy", "unknown"]
    memory_used_mib: int | None
    memory_total_mib: int | None
    utilization_percent: float | None
    temperature_c: float | None


class GeneralDisk(AccessContract):
    mount_points: tuple[str, ...]
    total_bytes: int | None
    used_bytes: int | None


def general_disks(disks: DiskObservation | None, *, current: bool) -> tuple[GeneralDisk, ...]:
    if disks is None:
        return ()
    return tuple(
        GeneralDisk(
            mount_points=tuple(volume.mount_points),
            total_bytes=volume.total_bytes if current and volume.quality == "ok" else None,
            used_bytes=volume.used_bytes if current and volume.quality == "ok" else None,
        )
        for volume in disks.volumes
    )


class GeneralNode(AccessContract):
    node_id: str
    status: str
    telemetry_status: str
    observed_at: AwareDatetime | None = None
    heartbeat_at: AwareDatetime | None = None
    system_observed_at: AwareDatetime | None = None
    system_freshness: Literal["CURRENT", "STALE", "MISSING"] = "MISSING"
    cpu_percent: float | None = None
    memory_total_bytes: int | None = None
    memory_available_bytes: int | None = None
    disks_freshness: Literal["CURRENT", "STALE", "MISSING"] = "MISSING"
    disks_observed_at: AwareDatetime | None = None
    disks_truncated: bool = False
    disks: tuple[GeneralDisk, ...] = ()
    gpus: tuple[GeneralGpu, ...] = ()


def general_node(snapshot: ResourceStatus, node_id: str) -> GeneralNode:
    item = next((item for item in snapshot.nodes if item.node.node_id == node_id), None)
    if item is None:
        return GeneralNode(node_id=node_id, status="UNKNOWN", telemetry_status="MISSING")
    node = item.node
    fresh = node.status == "ONLINE" and node.telemetry_status == "CURRENT"
    system = item.system if node.status == "ONLINE" and item.system_freshness == "CURRENT" else None
    memory = system.memory if system is not None and system.memory.quality == "ok" else None
    return GeneralNode(
        node_id=node.node_id,
        status=node.status,
        telemetry_status=node.telemetry_status,
        observed_at=node.observed_at,
        heartbeat_at=node.heartbeat_at,
        system_observed_at=item.system_observed_at,
        system_freshness=item.system_freshness,
        cpu_percent=system.cpu.utilization_percent
        if system is not None and system.cpu.quality == "ok"
        else None,
        memory_total_bytes=memory.total_bytes if memory else None,
        memory_available_bytes=memory.available_bytes if memory else None,
        disks_freshness=item.disks_freshness,
        disks_observed_at=item.disks_observed_at,
        disks_truncated=item.disks.truncated if item.disks else False,
        disks=general_disks(
            item.disks, current=node.status == "ONLINE" and item.disks_freshness == "CURRENT"
        ),
        gpus=tuple(
            GeneralGpu(
                index=gpu.index,
                name=gpu.model,
                state=gpu.observed_state if fresh and gpu.present else "unknown",
                memory_used_mib=gpu.memory_used_mib if fresh and gpu.present else None,
                memory_total_mib=gpu.memory_total_mib if fresh and gpu.present else None,
                utilization_percent=gpu.utilization_percent if fresh and gpu.present else None,
                temperature_c=gpu.temperature_c if fresh and gpu.present else None,
            )
            for gpu in node.gpus
        ),
    )


class GeneralHardwareQueries:
    def __init__(
        self, hardware: VegaService, namespace: IdentityNamespace, node_ids: tuple[str, ...]
    ) -> None:
        if not 1 <= len(node_ids) <= 8 or len(set(node_ids)) != len(node_ids):
            raise ValueError("General hardware requires explicit unique bounded nodes")
        for node in node_ids:
            AccessScope(type="node", id=node)
        self.hardware, self.namespace, self.node_ids = hardware, namespace, node_ids
        self.sessions = hardware.sessions
        self.access = AccessService(self.sessions)

    def read(self, actor: ExternalCommandActor, node_id: str) -> GeneralNode:
        actor = ExternalCommandActor.model_validate(actor.model_dump(mode="json"))
        if node_id not in self.node_ids:
            raise DomainError("PERMISSION_DENIED", "Node is outside the hardware interface", 403)
        if (actor.subject.provider, actor.subject.namespace) != (
            self.namespace.provider,
            self.namespace.namespace,
        ):
            raise DomainError("PERMISSION_DENIED", "Hardware identity namespace differs", 403)
        try:
            user_id = self._authorized_user(actor, node_id)
            value = general_node(self.hardware.resource_status(), node_id)
            if self._authorized_user(actor, node_id) != user_id:
                raise DomainError("PERMISSION_DENIED", "Current hardware identity differs", 403)
            return value
        except DBAPIError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "General hardware is unavailable", 503
            ) from None

    def _authorized_user(self, actor: ExternalCommandActor, node_id: str) -> UUID:
        with self.sessions() as db, db.no_autoflush:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
            transaction_budget(db, 100, 500, 1500)
            principal = self.access.resolve_external_in_transaction(db, actor.subject)
            if principal is None:
                raise DomainError(
                    "PERMISSION_DENIED", "Current hardware identity is unavailable", 403
                )
            self.access.require_in_transaction(
                db,
                AccessRequest(
                    user_id=principal.user_id,
                    permission="usage.read_general",
                    scope=AccessScope(type="node", id=node_id),
                ),
            )
            return principal.user_id
