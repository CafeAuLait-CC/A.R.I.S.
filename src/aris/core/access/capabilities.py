"""Public current-workspace capability catalog; callers never query access tables."""

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.orm import Session

from aris.core.access.admin_repo import AccessAdministrationRepository
from aris.core.access.capability_repo import CapabilityRepository
from aris.core.access.capability_schemas import CapabilityDirectory, CapabilityQuery
from aris.core.access.directory import AccessDirectoryQueries
from aris.core.access.member_repo import MemberRepository
from aris.core.contracts import DomainError


class CapabilityDirectoryQueries:
    def __init__(self, directory: AccessDirectoryQueries) -> None:
        self.directory = directory
        self.administration = directory.administration

    def require_in_transaction(self, session: Session, actor_id: UUID) -> None:
        self.directory._authority(session, actor_id)

    def read_in_transaction(
        self, session: Session, actor_id: UUID, query: CapabilityQuery
    ) -> CapabilityDirectory:
        query = CapabilityQuery.model_validate(query.model_dump(mode="json"))
        self.require_in_transaction(session, actor_id)
        namespace = self.administration.namespace
        identifiers = tuple(str(v) for v in query.user_ids)
        if MemberRepository(session).namespace_users(identifiers, namespace) != set(identifiers):
            raise DomainError("PERMISSION_DENIED", "Member belongs to a different directory", 403)
        repo = AccessAdministrationRepository(session)
        before = repo.directory_snapshot()
        if (
            before is None
            or not before[3]
            or before[:2] != (namespace.provider, namespace.namespace)
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Identity directory is unavailable", 503)
        facts = CapabilityRepository(session)
        try:
            result = CapabilityDirectory(
                namespace=namespace,
                revision=before[2],
                members=facts.members(query),
                bindings=facts.bindings(query),
                roles=facts.roles(query),
            )
        except ValidationError as error:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored capability facts are invalid", 503
            ) from error
        if len(result.members) != len(query.user_ids) or repo.directory_snapshot() != before:
            raise DomainError("CONFLICT", "Member access changed; read it again", 409)
        self.require_in_transaction(session, actor_id)
        return result
