"""Reservation capability policy over Core's public directory and administration services."""

from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.orm import Session

from aris.core.access.admin_schemas import (
    AdministrationBatch,
    AdministrationContext,
    BindRole,
    DefineRole,
)
from aris.core.access.administration import AccessAdministrationService
from aris.core.access.capabilities import CapabilityDirectoryQueries
from aris.core.access.capability_schemas import CapabilityDirectory, CapabilityQuery
from aris.core.access.directory import AccessDirectoryQueries
from aris.core.access.schemas import AccessScope, UserPrincipal
from aris.core.commands.budgets import transaction_budget
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.core.scheduler.schemas import canonical
from aris.modules.nova.coverage_schedule_schemas import schedule_fingerprint
from aris.modules.nova.node_access_schemas import (
    ManageNodeReservationAccess,
    MemberNodeAccess,
    MemberNodePermission,
    NodeReservationAccessView,
)

NODE_ROLE = "reservation_member"
OWNER_ROLE = "reservation_owner"
NODE_PERMISSIONS = ("reservation.create", "reservation.extend", "reservation.view_current")
OWNER_PERMISSIONS = (
    "reservation.cancel_own",
    "reservation.extend_own",
    "reservation.mine",
    "reservation.release_own",
)
LEGACY_NODE_ROLE = "reservation_trial_member"
LEGACY_OWNER_ROLE = "reservation_trial_reader"
CAPABILITIES = tuple(sorted((*NODE_PERMISSIONS, *OWNER_PERMISSIONS)))
ROLE_TEMPLATES = {
    NODE_ROLE: NODE_PERMISSIONS,
    OWNER_ROLE: OWNER_PERMISSIONS,
    LEGACY_NODE_ROLE: NODE_PERMISSIONS,
    LEGACY_OWNER_ROLE: OWNER_PERMISSIONS,
}


class NodeReservationAccessService:
    def __init__(
        self, administration: AccessAdministrationService, node_ids: tuple[str, ...]
    ) -> None:
        if (
            not 1 <= len(node_ids) <= 8
            or len(set(node_ids)) != len(node_ids)
            or not set(CAPABILITIES) <= administration.catalog
        ):
            raise ValueError(
                "Reservation access requires explicit nodes and its bounded permission catalog"
            )
        self.administration = administration
        self.sessions = administration.sessions
        self.clock = administration.clock
        self.directory = CapabilityDirectoryQueries(AccessDirectoryQueries(administration))
        self.nodes = tuple(sorted(node_ids))
        self.policy_fingerprint = schedule_fingerprint(
            "node_reservation_access_policy",
            canonical({"nodes": self.nodes, "roles": ROLE_TEMPLATES}),
        )

    def _capture(
        self, db: Session, actor: ActorContext, users: tuple[UUID, ...]
    ) -> CapabilityDirectory:
        value = self.directory.read_in_transaction(
            db,
            actor.actor_id,
            CapabilityQuery(
                user_ids=users, permissions=CAPABILITIES, role_names=tuple(ROLE_TEMPLATES)
            ),
        )
        for role in value.roles:
            if role.permissions != tuple(sorted(ROLE_TEMPLATES[role.role_name])):
                raise DomainError(
                    "CONFIGURATION_ERROR", "A reservation role has different permissions", 503
                )
        return value

    def _view(self, value: CapabilityDirectory) -> NodeReservationAccessView:
        members = []
        for member in value.members:
            bindings = tuple(v for v in value.bindings if v.user_id == member.user_id)
            rows = []
            for node in self.nodes:
                applicable = tuple(
                    v
                    for v in bindings
                    if v.scope == AccessScope(type="global", id="*")
                    or v.scope == AccessScope(type="node", id=node)
                )
                permissions = {p for binding in applicable for p in binding.permissions}
                others = tuple(
                    sorted(
                        {
                            v.role_name
                            for v in applicable
                            if v.role_name not in {NODE_ROLE, LEGACY_NODE_ROLE}
                            and {"reservation.create", "reservation.extend"}.intersection(
                                v.permissions
                            )
                        }
                        | {
                            v.role_name
                            for v in applicable
                            if v.role_name in {NODE_ROLE, LEGACY_NODE_ROLE}
                            and v.scope.type != "node"
                            and {"reservation.create", "reservation.extend"}.intersection(
                                v.permissions
                            )
                        }
                    )
                )
                rows.append(
                    MemberNodePermission(
                        node_id=node,
                        can_create="reservation.create" in permissions,
                        can_extend="reservation.extend" in permissions,
                        selected=bool(
                            {"reservation.create", "reservation.extend"}.intersection(permissions)
                        ),
                        editable=not others,
                        other_roles=others,
                    )
                )
            fingerprint = schedule_fingerprint(
                "member_reservation_access",
                canonical(
                    {
                        "policy": self.policy_fingerprint,
                        "member": member.model_dump(mode="json"),
                        "bindings": [v.model_dump(mode="json") for v in bindings],
                        "roles": [v.model_dump(mode="json") for v in value.roles],
                    }
                ),
            )
            members.append(
                MemberNodeAccess(
                    user_id=member.user_id,
                    display_name=member.display_name,
                    active=member.status == "active",
                    nodes=tuple(rows),
                    fingerprint=fingerprint,
                )
            )
        return NodeReservationAccessView(
            revision=value.revision,
            policy_fingerprint=self.policy_fingerprint,
            node_ids=self.nodes,
            members=tuple(members),
        )

    def read_in_transaction(
        self, db: Session, actor: ActorContext, users: tuple[UUID, ...]
    ) -> NodeReservationAccessView:
        return self._view(self._capture(db, actor, users))

    def manage_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        query: ManageNodeReservationAccess,
    ) -> dict[str, JsonValue]:
        query = ManageNodeReservationAccess.model_validate(query.model_dump(mode="json"))
        if execution.actor_id != principal.user_id or execution.scope != AccessScope(
            type="global", id="*"
        ):
            raise DomainError("PERMISSION_DENIED", "Reservation access actor or scope differs", 403)
        if query.policy_fingerprint != self.policy_fingerprint:
            raise DomainError("CONFLICT", "Node access settings changed; read them again", 409)
        transaction_budget(db, 1000, 4000, 16000)
        with transaction_savepoint(db):
            if (
                execution.execution_deadline is not None
                and self.clock() >= execution.execution_deadline
            ):
                raise DomainError("EXECUTION_EXPIRED", "Access change deadline passed", 409)
            captured = self._capture(db, execution, tuple(v.user_id for v in query.changes))
            view = self._view(captured)
            if view.revision != query.expected_revision:
                raise DomainError("CONFLICT", "Member access changed; read it again", 409)
            states = {m.user_id: m for m in view.members}
            batches = []
            for change in query.changes:
                current = states[change.user_id]
                if current.fingerprint != change.expected_fingerprint or not set(
                    change.node_ids
                ) <= set(self.nodes):
                    raise DomainError("CONFLICT", "Selected member access changed", 409)
                bindings = tuple(v for v in captured.bindings if v.user_id == change.user_id)
                desired = set(change.node_ids)
                updates = []
                for node in current.nodes:
                    allowed = node.node_id in desired
                    if not node.editable:
                        if allowed != node.selected:
                            raise DomainError(
                                "CONFLICT", "Another role controls this node's permissions", 409
                            )
                        continue
                    if allowed and not current.active and not node.selected:
                        raise DomainError(
                            "VALIDATION_ERROR",
                            "Restore the member before granting another node",
                            422,
                        )
                    scope = AccessScope(type="node", id=node.node_id)
                    for name in (NODE_ROLE, LEGACY_NODE_ROLE):
                        present = any(v.role_name == name and v.scope == scope for v in bindings)
                        target = allowed and name == NODE_ROLE
                        if present != target:
                            updates.append(
                                BindRole(
                                    user_id=change.user_id,
                                    role_name=name,
                                    scope=scope,
                                    present=target,
                                )
                            )
                if updates:
                    own_scope = AccessScope(type="global", id="*")
                    for name in (OWNER_ROLE, LEGACY_OWNER_ROLE):
                        present = any(
                            v.role_name == name and v.scope == own_scope for v in bindings
                        )
                        target = name == OWNER_ROLE
                        if present != target:
                            updates.append(
                                BindRole(
                                    user_id=change.user_id,
                                    role_name=name,
                                    scope=own_scope,
                                    present=target,
                                )
                            )
                    batches.append(tuple(updates))
            revision = view.revision
            changed = False
            if batches:
                defined = {r.role_name for r in captured.roles}
                definitions = tuple(
                    DefineRole(name=name, permissions=ROLE_TEMPLATES[name])
                    for name in (NODE_ROLE, OWNER_ROLE)
                    if name not in defined
                )
                all_batches = ([definitions] if definitions else []) + batches
                for changes in all_batches:
                    result = self.administration.apply_in_transaction(
                        db,
                        AdministrationContext(
                            actor_id=execution.actor_id,
                            request_id=execution.request_id,
                            reason="Update selected members' GPU reservation nodes.",
                        ),
                        AdministrationBatch(changes=changes, expected_revision=revision),
                    )
                    revision = result.revision
                    changed |= result.changed
            self.directory.require_in_transaction(db, execution.actor_id)
            return {"changed": changed, "revision": revision, "members": len(query.changes)}
