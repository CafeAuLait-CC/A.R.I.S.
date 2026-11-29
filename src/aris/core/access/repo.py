from collections.abc import Sequence

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from aris.core.access.models import (
    AccessDirectoryState,
    ExternalIdentity,
    NodeUserMapping,
    Permission,
    Role,
    RoleBinding,
    RolePermission,
    User,
)
from aris.core.access.schemas import (
    AccessRequest,
    AuthorizedUsersQuery,
    ExternalSubject,
    ExternalUserLookup,
    GlobalRoleQuery,
    NodeUserLookup,
    UserLabelQuery,
    WorkspaceMembershipQuery,
)


class AccessRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def user_labels(self, query: UserLabelQuery) -> Sequence[User]:
        # Historical owners keep a display label even after their account is disabled.
        return self.session.scalars(
            select(User)
            .where(User.id.in_([str(value) for value in query.user_ids]))
            .execution_options(populate_existing=True)
        ).all()

    def workspace_members(self, query: WorkspaceMembershipQuery) -> frozenset[str]:
        return frozenset(
            self.session.scalars(
                select(User.id)
                .join(ExternalIdentity, ExternalIdentity.user_id == User.id)
                .where(
                    User.id.in_(tuple(str(v) for v in query.user_ids)),
                    ExternalIdentity.provider == query.provider,
                    ExternalIdentity.namespace == query.namespace,
                )
                .distinct()
            )
        )

    def role_directory(self, *, freeze: bool) -> tuple[str | None, str | None, int, bool] | None:
        row = AccessDirectoryState
        statement = select(row.provider, row.namespace, row.revision, row.completed_at).where(
            row.id == "primary"
        )
        if freeze:
            statement = statement.with_for_update(read=True)
        value = self.session.execute(statement).one_or_none()
        return (value[0], value[1], value[2], value[3] is not None) if value else None

    def global_role_names(self, query: GlobalRoleQuery) -> tuple[str, ...]:
        return tuple(
            self.session.scalars(
                select(Role.name)
                .join(RoleBinding, RoleBinding.role_id == Role.id)
                .where(
                    RoleBinding.user_id == str(query.user_id),
                    RoleBinding.scope_type == "global",
                    RoleBinding.scope_id == "*",
                    Role.name.in_(query.role_names),
                )
                .distinct()
                .order_by(Role.name)
            )
        )

    def external_targets(self, lookup: ExternalUserLookup) -> Sequence[ExternalIdentity]:
        return self.session.scalars(
            select(ExternalIdentity)
            .join(User, User.id == ExternalIdentity.user_id)
            .where(
                User.id == str(lookup.user_id),
                User.status == "active",
                ExternalIdentity.provider == lookup.provider,
                ExternalIdentity.namespace == lookup.namespace,
            )
            .limit(2)
            .execution_options(populate_existing=True)
        ).all()

    def external_user(self, subject: ExternalSubject) -> User | None:
        return self.session.scalar(
            select(User)
            .join(ExternalIdentity, ExternalIdentity.user_id == User.id)
            .where(
                User.status == "active",
                ExternalIdentity.provider == subject.provider,
                ExternalIdentity.namespace == subject.namespace,
                ExternalIdentity.external_id == subject.external_id,
            )
        )

    def mapped_node_user(self, lookup: NodeUserLookup) -> User | None:
        return self.session.scalar(
            select(User)
            .join(NodeUserMapping, NodeUserMapping.user_id == User.id)
            .where(
                User.status == "active",
                NodeUserMapping.node_id == lookup.node_id,
                NodeUserMapping.os_username == lookup.os_username,
                NodeUserMapping.confidence == "verified",
                NodeUserMapping.source == "manual",
            )
        )

    def permitted_user(self, request: AccessRequest) -> User | None:
        return self.session.scalar(
            select(User)
            .join(RoleBinding, RoleBinding.user_id == User.id)
            .join(RolePermission, RolePermission.role_id == RoleBinding.role_id)
            .join(Permission, Permission.id == RolePermission.permission_id)
            .where(
                User.id == str(request.user_id),
                User.status == "active",
                Permission.name == request.permission,
                or_(
                    and_(RoleBinding.scope_type == "global", RoleBinding.scope_id == "*"),
                    and_(
                        RoleBinding.scope_type == request.scope.type,
                        RoleBinding.scope_id == request.scope.id,
                    ),
                ),
            )
            .limit(1)
        )

    def permitted_users(self, query: AuthorizedUsersQuery) -> Sequence[tuple[str, str, str, int]]:
        targets = (
            select(func.count())
            .select_from(ExternalIdentity)
            .where(
                ExternalIdentity.user_id == User.id,
                ExternalIdentity.provider == query.provider,
                ExternalIdentity.namespace == query.namespace,
            )
            .correlate(User)
            .scalar_subquery()
        )
        clauses = [
            User.id.in_([str(value) for value in query.user_ids]),
            User.status == "active",
            targets > 0,
        ]
        for requirement in query.requirements:
            clauses.append(
                select(RoleBinding.id)
                .join(RolePermission, RolePermission.role_id == RoleBinding.role_id)
                .join(Permission, Permission.id == RolePermission.permission_id)
                .where(
                    RoleBinding.user_id == User.id,
                    Permission.name == requirement.permission,
                    or_(
                        and_(RoleBinding.scope_type == "global", RoleBinding.scope_id == "*"),
                        and_(
                            RoleBinding.scope_type == requirement.scope.type,
                            RoleBinding.scope_id == requirement.scope.id,
                        ),
                    ),
                )
                .correlate(User)
                .exists()
            )
        rows = self.session.execute(
            select(User.id, User.display_name, User.timezone, targets).where(*clauses)
        ).all()
        return [(row[0], row[1], row[2], row[3]) for row in rows]
