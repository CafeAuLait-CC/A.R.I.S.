"""Private bulk capability queries for one current identity directory."""

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.access.capability_schemas import (
    CapabilityBinding,
    CapabilityMember,
    CapabilityQuery,
    CapabilityRole,
)
from aris.core.access.models import Permission, Role, RoleBinding, RolePermission, User
from aris.core.access.schemas import AccessScope
from aris.core.contracts import DomainError


class CapabilityRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def members(self, query: CapabilityQuery) -> tuple[CapabilityMember, ...]:
        return tuple(
            CapabilityMember(user_id=id, display_name=name, status=status)
            for id, name, status in self.session.execute(
                select(User.id, User.display_name, User.status)
                .where(User.id.in_(tuple(str(v) for v in query.user_ids)))
                .order_by(User.id)
            )
        )

    def bindings(self, query: CapabilityQuery) -> tuple[CapabilityBinding, ...]:
        rows = self.session.execute(
            select(
                RoleBinding.user_id,
                Role.name,
                RoleBinding.scope_type,
                RoleBinding.scope_id,
                Permission.name,
            )
            .join(Role, Role.id == RoleBinding.role_id)
            .join(RolePermission, RolePermission.role_id == Role.id)
            .join(Permission, Permission.id == RolePermission.permission_id)
            .where(
                RoleBinding.user_id.in_(tuple(str(v) for v in query.user_ids)),
                Permission.name.in_(query.permissions),
            )
            .order_by(
                RoleBinding.user_id,
                Role.name,
                RoleBinding.scope_type,
                RoleBinding.scope_id,
                Permission.name,
            )
            .limit(4097)
        ).all()
        if len(rows) > 4096:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Capability inventory exceeds its budget", 503
            )
        values: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
        for user, name, kind, scope, permission in rows:
            values[user, name, kind, scope].append(permission)
        if len(values) > 256:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Capability bindings exceed their budget", 503
            )
        return tuple(
            CapabilityBinding(
                user_id=user,
                role_name=name,
                scope=AccessScope(type=kind, id=scope),
                permissions=tuple(permissions),
            )
            for (user, name, kind, scope), permissions in values.items()
        )

    def roles(self, query: CapabilityQuery) -> tuple[CapabilityRole, ...]:
        rows = self.session.execute(
            select(Role.name, Permission.name)
            .outerjoin(RolePermission, RolePermission.role_id == Role.id)
            .outerjoin(Permission, Permission.id == RolePermission.permission_id)
            .where(Role.name.in_(query.role_names))
            .order_by(Role.name, Permission.name)
            .limit(521)
        ).all()
        if len(rows) > 520:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Capability role inventory exceeds its budget", 503
            )
        values: dict[str, list[str]] = {}
        for name, permission in rows:
            values.setdefault(name, [])
            if permission is not None:
                values[name].append(permission)
        return tuple(
            CapabilityRole(role_name=name, permissions=tuple(permissions))
            for name, permissions in values.items()
        )
