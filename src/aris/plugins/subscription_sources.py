"""Pinned declarations and current read grants; preparation never invokes a role tool."""

from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.access.service import AccessService
from aris.core.contracts import DomainError
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.read_plan import ReadPlan
from aris.plugins.builtins import WORKFLOW_CAPABILITIES
from aris.plugins.host import ReadWorkflowHost, RunReadWorkflow
from aris.plugins.manifest import ReadWorkflowManifest
from aris.plugins.registry_repo import ReadWorkflowRepository
from aris.plugins.registry_service import ReadWorkflowRegistry
from aris.plugins.subscription_schemas import (
    SUBSCRIPTION_CAPABILITIES,
    CreateReadSubscription,
    SubscriptionSource,
)


class SubscriptionSources:
    def __init__(
        self,
        registry: ReadWorkflowRegistry,
        runtime: FunctionalReadRuntime,
        node_ids: tuple[str, ...],
    ) -> None:
        if not node_ids or len(node_ids) > 8 or len(set(node_ids)) != len(node_ids):
            raise ValueError("Read subscriptions require explicit unique node scopes")
        self.registry, self.runtime, self.nodes = registry, runtime, node_ids
        self.access = AccessService(registry.sessions)

    def current(
        self, db: Session, request: RunReadWorkflow, *, lock: bool = False
    ) -> tuple[ReadWorkflowManifest, SubscriptionSource]:
        builtin = next(
            (row for row in self.registry.builtins if row.plugin_id == request.plugin_id), None
        )
        if builtin is not None:
            manifest, revision = builtin, 0
        else:
            row = ReadWorkflowRepository(db, self.registry.namespace.namespace).get(
                request.plugin_id, lock=lock
            )
            if row is None or row.state != "enabled":
                raise DomainError("PLUGIN_CHANGED", "This workflow is no longer enabled", 409)
            current = self.registry.view(row)
            manifest, revision = current.manifest, current.revision
        if (manifest.version, manifest.fingerprint) != (request.version, request.fingerprint):
            raise DomainError(
                "PLUGIN_CHANGED", "Reload the current workflow before scheduling", 409
            )
        return manifest, SubscriptionSource(
            plugin_id=manifest.plugin_id,
            version=manifest.version,
            fingerprint=manifest.fingerprint,
            revision=revision,
        )

    def prepare(
        self, db: Session, owner: UUID, request: CreateReadSubscription, *, lock: bool = False
    ) -> tuple[ReadWorkflowManifest, ReadPlan]:
        manifest, source = self.current(db, request.workflow, lock=lock)
        if source != request.source:
            raise DomainError("PLUGIN_CHANGED", "The workflow revision changed", 409)
        if set(manifest.permissions) - SUBSCRIPTION_CAPABILITIES:
            raise DomainError(
                "SUBSCRIPTION_NOT_SUPPORTED",
                "Scheduled queries currently support GPU status, own usage, quota and reservations",
                422,
            )
        host = ReadWorkflowHost(
            self.runtime,
            approved_capabilities=WORKFLOW_CAPABILITIES,
            clock=self.registry.clock,
        )
        host.install(manifest, approved_permissions=frozenset(manifest.permissions))
        plan = host.prepare(request.workflow)
        grants: dict[tuple[str, str, str], AccessRequest] = {}
        for task in plan.tasks:
            if task.references or task.run_when != "all_available":
                raise DomainError(
                    "SUBSCRIPTION_NOT_SUPPORTED",
                    "Scheduled queries require fixed parameter scopes",
                    422,
                )
            tool = task.call.name
            if tool not in SUBSCRIPTION_CAPABILITIES or not any(
                item.name == tool for item in self.runtime.manifest(task.role_id).tools
            ):
                raise DomainError("TOOL_NOT_ALLOWED", "This scheduled query is unavailable", 403)
            self.runtime.validate_call(task.role_id, task.call)
            if tool == "nova.reservations.mine":
                permission, scope = "reservation.mine", AccessScope(type="global", id="*")
            else:
                node = task.call.arguments.get("node_id")
                if not isinstance(node, str) or node not in self.nodes:
                    raise DomainError("PERMISSION_DENIED", "Node is outside this workspace", 403)
                permission = (
                    "usage.read_general" if tool == "vega.hardware.general" else "usage.read_own"
                )
                scope = AccessScope(type="node", id=node)
            grants[(permission, scope.type, scope.id)] = AccessRequest(
                user_id=owner, permission=permission, scope=scope
            )
        for grant in grants.values():
            self.access.require_in_transaction(db, grant)
        return manifest, plan

    def host(self, manifest: ReadWorkflowManifest) -> ReadWorkflowHost:
        host = ReadWorkflowHost(
            self.runtime,
            approved_capabilities=WORKFLOW_CAPABILITIES,
            clock=self.registry.clock,
        )
        host.install(manifest, approved_permissions=frozenset(manifest.permissions))
        return host
