"""Confirmed, append-only selection of an approved shadow policy."""

from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, UserPrincipal
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.nova.policy_approval_review_schemas import PolicyApprovalReviewQuery
from aris.modules.nova.policy_approval_review_service import PolicyApprovalReviewService
from aris.modules.nova.policy_catalog_repo import PolicyCatalogRepository
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.policy_publication_repo import PolicyPublicationRepository
from aris.modules.nova.policy_publication_schemas import (
    PolicyPublicationPage,
    PolicyPublicationPreview,
    PolicyPublicationQuery,
    PolicyPublicationRequirements,
    PublicationReference,
    PublicationSigner,
    PublishPolicy,
    StoredPolicyPublication,
    publication_fingerprint,
    publication_summary,
)
from aris.modules.nova.policy_schemas import PolicyName

PUBLISH_PERMISSION = "policy.publish"


class PolicyPublicationService:
    def __init__(
        self,
        reviews: PolicyApprovalReviewService,
        requirements: PolicyPublicationRequirements,
        *,
        writing_enabled: bool = False,
    ) -> None:
        if reviews.requirements != requirements.review:
            raise ValueError("publication requires matching approval review configuration")
        self.reviews, self.catalog, self.sessions = reviews, reviews.catalog, reviews.sessions
        self.requirements = PolicyPublicationRequirements.model_validate(
            requirements.model_dump(mode="json")
        )
        self.writing_enabled = writing_enabled

    def require_writer(self) -> None:
        if not self.writing_enabled:
            raise DomainError("NOT_FOUND", "Policy publication is not enabled", 404)

    def _authorize(self, db: Session, actor: ActorContext) -> None:
        self.catalog.access.require_in_transaction(
            db,
            AccessRequest(
                user_id=actor.actor_id,
                permission=PUBLISH_PERMISSION,
                scope=GLOBAL_SCOPE,
            ),
        )
        self.catalog._authorize(db, actor)
        if not self.reviews._requester(db, actor, self.requirements.review, publication=True):
            raise DomainError(
                "PERMISSION_DENIED", "Publisher is unavailable in this workspace", 403
            )
        if self.reviews.requirements != self.requirements.review:
            raise DomainError("CONFLICT", "Publication review requirements changed", 409)

    def _configured(self, query: PolicyPublicationQuery) -> None:
        if query.expected_requirements_fingerprint != self.requirements.fingerprint:
            raise DomainError("CONFLICT", "Publication requirements changed", 409)

    def _current(
        self,
        db: Session,
        actor: ActorContext,
        query: PolicyPublicationQuery,
    ) -> StoredPolicyPublication | None:
        self._authorize(db, actor)
        self._configured(query)
        repo = PolicyPublicationRepository(db)
        namespace = self.requirements.review.namespace.namespace
        current = repo.current(namespace, query.source.name)
        if (current.reference if current else None) != query.expected_current:
            raise DomainError("CONFLICT", "Current shadow policy changed; review again", 409)
        if current is not None and current.published_at > self.catalog._now():
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Publication clock is ahead of current time", 503
            )
        if query.rollback_to is not None:
            target = repo.get(namespace, query.source.name, query.rollback_to.id)
            if target is None:
                raise DomainError("NOT_FOUND", "Rollback publication was not found", 404)
            if (
                target.reference != query.rollback_to
                or current is None
                or target.revision >= current.revision
                or (target.request.source, target.request.expected_source_fingerprint)
                != (query.source, query.expected_source_fingerprint)
            ):
                raise DomainError(
                    "CONFLICT", "Rollback target differs from this earlier publication", 409
                )
        if (
            current is not None
            and current.request.expected_source_fingerprint == query.expected_source_fingerprint
        ):
            raise DomainError("CONFLICT", "This source is already the current shadow policy", 409)
        return current

    def _preview_in_transaction(
        self,
        db: Session,
        actor: ActorContext,
        query: PolicyPublicationQuery,
    ) -> PolicyPublicationPreview:
        self._current(db, actor, query)
        review = self.reviews.publication_review_in_transaction(
            db,
            actor,
            PolicyApprovalReviewQuery(
                source=query.source,
                expected_source_fingerprint=query.expected_source_fingerprint,
                expected_review_requirements_fingerprint=self.requirements.review.fingerprint,
            ),
        )
        self._current(db, actor, query)
        return PolicyPublicationPreview(
            query=query,
            source_id=review.source_id,
            requirements=self.requirements,
            review=review,
        )

    def preview(
        self, actor: ActorContext, query: PolicyPublicationQuery
    ) -> PolicyPublicationPreview:
        query = PolicyPublicationQuery.model_validate(query.model_dump(mode="json"))
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(db, 100, 1500, 4000)
                return self._preview_in_transaction(db, actor, query)
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Publication preview database is unavailable", 503
            ) from None

    def _execution(self, db: Session, execution: CommandExecution) -> None:
        self.require_writer()
        self._authorize(db, execution)
        if (
            execution.execution_deadline is not None
            and self.catalog._now() >= execution.execution_deadline
        ):
            raise DomainError("EXECUTION_EXPIRED", "Publication execution deadline passed", 409)

    def publish_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: PublishPolicy,
    ) -> dict[str, str | int | bool]:
        if execution.actor_id != principal.user_id or execution.scope != GLOBAL_SCOPE:
            raise DomainError("PERMISSION_DENIED", "Publication actor or scope differs", 403)
        request = PublishPolicy.model_validate(request.model_dump(mode="json"))
        query = PolicyPublicationQuery.model_validate(
            request.model_dump(mode="json", exclude={"expected_review_fingerprint", "reason"})
        )
        transaction_budget(db, 100, 1500, 5000)
        with transaction_savepoint(db):
            self._execution(db, execution)
            repo = PolicyPublicationRepository(db)
            previous = repo.command(execution.command_id)
            if previous is not None:
                if (previous.request, previous.published_by, previous.requirements) != (
                    request,
                    principal.user_id,
                    self.requirements,
                ):
                    raise DomainError(
                        "CONFLICT", "Publication differs from its original command", 409
                    )
                return self._receipt(previous, created=False)
            repo.lock_channel(self.requirements.review.namespace.namespace, request.source.name)
            PolicyCatalogRepository(db).lock_source(request.source)
            self._execution(db, execution)
            current = self._current(db, execution, query)
            preview = self._preview_in_transaction(db, execution, query)
            if preview.review.fingerprint != request.expected_review_fingerprint:
                raise DomainError(
                    "CONFLICT", "Approval statements changed; review publication again", 409
                )
            if preview.review.outcome != "minimum_met":
                raise DomainError(
                    "POLICY_REVIEW_INCOMPLETE", "Required current approvals are not met", 409
                )
            now = self.catalog._now()
            draft = StoredPolicyPublication.model_construct(
                id=uuid5(
                    NAMESPACE_URL, "aris.nova.policy_publication:" + str(execution.command_id)
                ),
                revision=current.revision + 1 if current else 1,
                request=request,
                source_id=preview.source_id,
                requirements=self.requirements,
                published_by=principal.user_id,
                command_id=execution.command_id,
                request_id=execution.request_id,
                published_at=now,
                signers=tuple(
                    PublicationSigner(
                        approval=PublicationReference(
                            id=item.approval.id, fingerprint=item.approval.fingerprint
                        ),
                        user_id=item.approval.approved_by,
                        expires_at=item.approval.expires_at,
                    )
                    for item in preview.review.entries
                    if item.state == "counted"
                ),
                fingerprint="0" * 64,
            )
            value = StoredPolicyPublication.model_validate(
                {
                    **draft.model_dump(mode="json"),
                    "fingerprint": publication_fingerprint(draft),
                }
            )
            self._execution(db, execution)
            if not repo.insert(value):
                raise DomainError("CONFLICT", "Publication command was concurrently recorded", 409)
            self._event(db, execution, value)
            db.flush()
            self._execution(db, execution)
            final_review = self.reviews.publication_review_in_transaction(
                db,
                execution,
                preview.review.query,
            )
            if final_review.fingerprint != request.expected_review_fingerprint:
                raise DomainError(
                    "CONFLICT", "Approval qualifications changed during publication", 409
                )
            return self._receipt(value, created=True)

    @staticmethod
    def _receipt(value: StoredPolicyPublication, *, created: bool) -> dict[str, str | int | bool]:
        return {
            "id": str(value.id),
            "fingerprint": value.fingerprint,
            "revision": value.revision,
            "mode": "shadow",
            "created": created,
            "enforcement_performed": False,
        }

    def _event(
        self, db: Session, execution: CommandExecution, value: StoredPolicyPublication
    ) -> None:
        event_id, action = str(uuid4()), "policy.shadow_published"
        db.add(
            DomainEvent(
                event_id=event_id,
                event_type=action,
                event_version=1,
                aggregate_type="policy_publication",
                aggregate_id=str(value.id),
                aggregate_version=value.revision,
                occurred_at=value.published_at,
                recorded_at=value.published_at,
                actor=str(execution.actor_id),
                correlation_id=execution.request_id,
                causation_id=str(execution.command_id),
                payload={
                    "publication_id": str(value.id),
                    "name": value.request.source.name,
                    "source_version": value.request.source.version,
                    "revision": value.revision,
                    "fingerprint": value.fingerprint,
                    "enforcement_performed": False,
                },
            )
        )
        db.flush()
        db.add(OutboxEntry(event_id=event_id, created_at=value.published_at))
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor=str(execution.actor_id),
                action=action,
                target=str(value.id),
                request_id=execution.request_id,
                recorded_at=value.published_at,
                changes={
                    "command_id": str(execution.command_id),
                    "reason": value.request.reason,
                    "revision": value.revision,
                    "fingerprint": value.fingerprint,
                    "rollback_to": str(value.request.rollback_to.id)
                    if value.request.rollback_to
                    else None,
                },
            )
        )

    def history(
        self,
        actor: ActorContext,
        name: str,
        *,
        before: int | None = None,
        limit: int = 10,
    ) -> PolicyPublicationPage:
        from pydantic import TypeAdapter

        name = TypeAdapter(PolicyName).validate_python(name)
        if (
            type(limit) is not int
            or not 1 <= limit <= 50
            or (before is not None and (type(before) is not int or before < 1))
        ):
            raise ValueError("publication page is outside its limits")
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(db, 100, 1000, 3000)
                self._authorize(db, actor)
                repo = PolicyPublicationRepository(db)
                namespace = self.requirements.review.namespace.namespace
                current = repo.current(namespace, name)
                values = repo.page(namespace, name, before, limit)
                self._authorize(db, actor)
                return PolicyPublicationPage(
                    current=publication_summary(current) if current else None,
                    items=tuple(publication_summary(v) for v in values[:limit]),
                    next_before_revision=values[limit - 1].revision
                    if len(values) > limit
                    else None,
                )
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Publication history database is unavailable", 503
            ) from None
