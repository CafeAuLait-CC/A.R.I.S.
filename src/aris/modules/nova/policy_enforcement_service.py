"""Confirmed formal selections; no draft or shadow choice activates itself."""

from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import JsonValue, TypeAdapter
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import UserPrincipal
from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.commands.schemas import ActorContext, CommandExecution
from aris.core.contracts import DomainError
from aris.core.db import transaction_savepoint
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.nova.policy_approval_review_schemas import PolicyApprovalReviewQuery
from aris.modules.nova.policy_catalog_repo import PolicyCatalogRepository
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.policy_enforcement_repo import PolicyEnforcementRepository
from aris.modules.nova.policy_enforcement_schemas import (
    ConfigurePolicyEnforcement,
    PolicyEnforcementPage,
    PolicyEnforcementPreview,
    PolicyEnforcementQuery,
    PolicyEnforcementRequirements,
    StoredPolicyEnforcement,
    enforcement_summary,
)
from aris.modules.nova.policy_enforcement_support import (
    require_enforcement_source,
    validate_enforcement_runtime,
)
from aris.modules.nova.policy_publication_repo import PolicyPublicationRepository
from aris.modules.nova.policy_publication_schemas import PublicationReference, PublicationSigner
from aris.modules.nova.policy_publication_service import PolicyPublicationService
from aris.modules.nova.policy_schemas import PolicyName
from aris.modules.nova.policy_source import compile_policy
from aris.modules.nova.quota_settings_repo import QuotaSettingsRepository


class PolicyEnforcementService:
    def __init__(
        self,
        publications: PolicyPublicationService,
        requirements: PolicyEnforcementRequirements,
        *,
        writing_enabled: bool = False,
    ) -> None:
        self.requirements = PolicyEnforcementRequirements.model_validate(
            requirements.model_dump(mode="json")
        )
        validate_enforcement_runtime(self.requirements.runtime)
        if publications.requirements.review != self.requirements.review:
            raise ValueError("Formal selection requires the configured current source reviewers")
        self.publications = publications
        self.sessions, self.catalog = publications.sessions, publications.catalog
        self.writing_enabled = writing_enabled

    def require_writer(self) -> None:
        if not self.writing_enabled:
            raise DomainError("NOT_FOUND", "Formal policy selection is not enabled", 404)

    def _authorize(self, db: Session, actor: ActorContext) -> None:
        self.publications._authorize(db, actor)
        if self.publications.requirements.review != self.requirements.review:
            raise DomainError("CONFLICT", "Formal source review configuration changed", 409)

    def _current(
        self, db: Session, actor: ActorContext, query: PolicyEnforcementQuery
    ) -> StoredPolicyEnforcement | None:
        self._authorize(db, actor)
        runtime = self.requirements.runtime
        if (
            QuotaSettingsRepository(db).current(runtime.namespace.namespace, runtime.name)
            is not None
        ):
            raise DomainError(
                "CONFLICT", "Use the current quota settings to change this policy", 409
            )
        if (
            query.name != runtime.name
            or query.expected_requirements_fingerprint != self.requirements.fingerprint
        ):
            raise DomainError("CONFLICT", "Formal execution configuration changed", 409)
        current = PolicyEnforcementRepository(db).current(runtime.namespace.namespace, query.name)
        if (current.reference if current is not None else None) != query.expected_current:
            raise DomainError("CONFLICT", "Current formal selection changed; review again", 409)
        if current is not None and current.published_at > self.catalog._now():
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Formal selection clock is ahead", 503)
        if not query.enabled and (current is None or not current.request.enabled):
            raise DomainError("CONFLICT", "Formal quota is already disabled", 409)
        if (
            query.enabled
            and current is not None
            and current.request.enabled
            and current.request.source == query.source
            and current.request.expected_source_fingerprint == query.expected_source_fingerprint
            and current.request.quota_period_basis == query.quota_period_basis
            and current.requirements == self.requirements
        ):
            raise DomainError("CONFLICT", "These formal rules are already selected", 409)
        return current

    def _preview(
        self, db: Session, actor: ActorContext, query: PolicyEnforcementQuery
    ) -> PolicyEnforcementPreview:
        current = self._current(db, actor, query)
        review = None
        source_id = None
        if query.enabled:
            if query.source is None or query.expected_source_fingerprint is None:
                raise DomainError("VALIDATION_ERROR", "Formal source is required", 422)
            namespace = self.requirements.runtime.namespace.namespace
            shadow = PolicyPublicationRepository(db).current(namespace, query.name)
            if (
                shadow is None
                or shadow.reference != query.expected_shadow
                or shadow.request.source != query.source
                or shadow.request.expected_source_fingerprint != query.expected_source_fingerprint
            ):
                raise DomainError("CONFLICT", "The selected trial source changed", 409)
            source = self.catalog.exact_in_transaction(db, actor, query.source)
            if source.fingerprint != query.expected_source_fingerprint:
                raise DomainError("CONFLICT", "Formal source fingerprint differs", 409)
            require_enforcement_source(compile_policy(source.source), self.requirements.runtime)
            source_id = source.id
            review = self.publications.reviews.publication_review_in_transaction(
                db,
                actor,
                PolicyApprovalReviewQuery(
                    source=query.source,
                    expected_source_fingerprint=query.expected_source_fingerprint,
                    expected_review_requirements_fingerprint=self.requirements.review.fingerprint,
                ),
            )
        self._current(db, actor, query)
        return PolicyEnforcementPreview(
            query=query,
            requirements=self.requirements,
            current=enforcement_summary(current) if current is not None else None,
            source_id=source_id,
            review=review,
        )

    def preview(
        self, actor: ActorContext, query: PolicyEnforcementQuery
    ) -> PolicyEnforcementPreview:
        query = PolicyEnforcementQuery.model_validate(query.model_dump(mode="json"))
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(db, 100, 1500, 4000)
                return self._preview(db, actor, query)
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Formal policy preview is unavailable", 503
            ) from None

    def _execution(self, db: Session, execution: CommandExecution) -> None:
        self.require_writer()
        self._authorize(db, execution)
        if (
            execution.execution_deadline is not None
            and self.catalog._now() >= execution.execution_deadline
        ):
            raise DomainError("EXECUTION_EXPIRED", "Formal policy execution deadline passed", 409)

    def configure_in_transaction(
        self,
        db: Session,
        execution: CommandExecution,
        principal: UserPrincipal,
        request: ConfigurePolicyEnforcement,
    ) -> dict[str, JsonValue]:
        if execution.actor_id != principal.user_id or execution.scope != GLOBAL_SCOPE:
            raise DomainError("PERMISSION_DENIED", "Formal policy actor or scope differs", 403)
        request = ConfigurePolicyEnforcement.model_validate(request.model_dump(mode="json"))
        query = PolicyEnforcementQuery.model_validate(
            request.model_dump(mode="json", exclude={"expected_review_fingerprint"})
        )
        transaction_budget(db, 100, 1500, 5000)
        with transaction_savepoint(db):
            self._execution(db, execution)
            repo = PolicyEnforcementRepository(db)
            previous = repo.command(execution.command_id)
            if previous is not None:
                if (previous.request, previous.published_by, previous.requirements) != (
                    request,
                    principal.user_id,
                    self.requirements,
                ):
                    raise DomainError("CONFLICT", "Formal command differs from its original", 409)
                return self._receipt(previous, created=False)
            namespace = self.requirements.runtime.namespace.namespace
            repo.lock_channel(namespace, request.name)
            if request.source is not None:
                PolicyPublicationRepository(db).lock_channel(namespace, request.name)
                PolicyCatalogRepository(db).lock_source(request.source)
            self._execution(db, execution)
            current = self._current(db, execution, query)
            preview = self._preview(db, execution, query)
            if request.enabled and (
                preview.review is None or preview.review.outcome != "minimum_met"
            ):
                raise DomainError("POLICY_REVIEW_INCOMPLETE", "Current approvals are not met", 409)
            if (preview.review.fingerprint if preview.review is not None else None) != (
                request.expected_review_fingerprint
            ):
                raise DomainError("CONFLICT", "Approval statements changed; review again", 409)
            draft = StoredPolicyEnforcement.model_construct(
                id=uuid5(
                    NAMESPACE_URL, "aris.nova.policy_enforcement:" + str(execution.command_id)
                ),
                revision=current.revision + 1 if current is not None else 1,
                request=request,
                source_id=preview.source_id,
                requirements=self.requirements,
                published_by=principal.user_id,
                command_id=execution.command_id,
                request_id=execution.request_id,
                published_at=self.catalog._now(),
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
                )
                if preview.review is not None
                else (),
                fingerprint="0" * 64,
            )
            value = StoredPolicyEnforcement.model_validate(
                {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
            )
            self._execution(db, execution)
            if not repo.insert(value):
                raise DomainError("CONFLICT", "Formal command was concurrently recorded", 409)
            self._event(db, execution, value)
            db.flush()
            self._execution(db, execution)
            if preview.review is not None:
                final = self.publications.reviews.publication_review_in_transaction(
                    db, execution, preview.review.query
                )
                if final.fingerprint != request.expected_review_fingerprint:
                    raise DomainError("CONFLICT", "Approval qualifications changed", 409)
            return self._receipt(value, created=True)

    @staticmethod
    def _receipt(value: StoredPolicyEnforcement, *, created: bool) -> dict[str, JsonValue]:
        return {
            "id": str(value.id),
            "fingerprint": value.fingerprint,
            "revision": value.revision,
            "enabled": value.request.enabled,
            "created": created,
            "mode": "enforced" if value.request.enabled else "disabled",
        }

    @staticmethod
    def _event(db: Session, execution: CommandExecution, value: StoredPolicyEnforcement) -> None:
        event_id, action = str(uuid4()), "policy.enforcement_changed"
        payload = {
            "selection_id": str(value.id),
            "name": value.request.name,
            "enabled": value.request.enabled,
            "revision": value.revision,
            "fingerprint": value.fingerprint,
        }
        db.add(
            DomainEvent(
                event_id=event_id,
                event_type=action,
                event_version=1,
                aggregate_type="policy_enforcement",
                aggregate_id=str(value.id),
                aggregate_version=value.revision,
                occurred_at=value.published_at,
                recorded_at=value.published_at,
                actor=str(execution.actor_id),
                correlation_id=execution.request_id,
                causation_id=str(execution.command_id),
                payload=payload,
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
                changes={**payload, "command_id": str(execution.command_id)},
            )
        )

    def history(
        self, actor: ActorContext, name: str, *, before: int | None = None, limit: int = 10
    ) -> PolicyEnforcementPage:
        name = TypeAdapter(PolicyName).validate_python(name)
        if (
            name != self.requirements.runtime.name
            or not 1 <= limit <= 50
            or (before is not None and (type(before) is not int or before < 1))
        ):
            raise DomainError("VALIDATION_ERROR", "Formal policy page parameters differ", 422)
        try:
            with self.sessions() as db, db.no_autoflush:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION READ ONLY"))
                transaction_budget(db, 100, 1000, 3000)
                self._authorize(db, actor)
                repo = PolicyEnforcementRepository(db)
                namespace = self.requirements.runtime.namespace.namespace
                current = repo.current(namespace, name)
                values = repo.page(namespace, name, before, limit)
                self._authorize(db, actor)
                return PolicyEnforcementPage(
                    current=enforcement_summary(current) if current is not None else None,
                    items=tuple(enforcement_summary(value) for value in values[:limit]),
                    next_before_revision=values[limit - 1].revision
                    if len(values) > limit
                    else None,
                )
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Formal policy history is unavailable", 503
            ) from None
