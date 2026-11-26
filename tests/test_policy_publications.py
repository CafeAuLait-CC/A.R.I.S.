from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import Permission, Role, RoleBinding, RolePermission
from aris.core.commands.schemas import CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.core.db import SCHEMA_REVISION
from aris.core.events import DomainEvent
from aris.modules.nova.models import PolicyPublicationRow
from aris.modules.nova.policy_approval_review_service import PolicyApprovalReviewService
from aris.modules.nova.policy_catalog_commands import RecordPolicyDraftCommand
from aris.modules.nova.policy_catalog_schemas import PolicySourceReference
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.policy_history_record_schemas import historical_context_fingerprint
from aris.modules.nova.policy_publication_commands import PublishShadowPolicyCommand
from aris.modules.nova.policy_publication_schemas import (
    PolicyPublicationQuery,
    PolicyPublicationRequirements,
    PublicationReference,
    PublishPolicy,
)
from aris.modules.nova.policy_publication_service import PolicyPublicationService
from tests.test_policy_approval_review import (
    adjustments,
    admin_state,
    approval,
    approval_review,
    catalog_state,
    closed,
    command_state,
    confirm,
    coverage,
    derivations,
    endorse,
    evidence,
    history_state,
    history_surface,
    ledger,
    pending,
    pending_revoke,
    recording,
    review_surface,
    windows,
)

__all__ = [
    "adjustments",
    "admin_state",
    "approval",
    "approval_review",
    "catalog_state",
    "closed",
    "command_state",
    "coverage",
    "derivations",
    "evidence",
    "history_state",
    "history_surface",
    "ledger",
    "recording",
    "review_surface",
    "windows",
]


@pytest.fixture
def publication(approval_review):
    r = approval_review
    s = r.state
    endorse(r)
    role, permission, binding = str(uuid4()), str(uuid4()), str(uuid4())
    with s.service.sessions.begin() as db:
        db.add_all(
            [
                Role(id=role, name="fixture-publisher"),
                Permission(id=permission, name="policy.publish"),
            ]
        )
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(
            RoleBinding(
                id=binding,
                user_id=str(r.other.actor_id),
                role_id=role,
                scope_type="global",
                scope_id="*",
            )
        )
        # Publication authority does not imply endorsement authority.
        approver = db.scalar(select(Permission.id).where(Permission.name == "policy.approve"))
        other_role = db.scalar(select(RoleBinding.role_id).where(RoleBinding.id == r.other_binding))
        db.execute(
            delete(RolePermission).where(
                RolePermission.role_id == other_role, RolePermission.permission_id == approver
            )
        )
    requirements = PolicyPublicationRequirements(
        review=r.service.requirements.model_copy(update={"minimum_distinct_approvers": 1}),
        implementation_ref="fixture-shadow-evaluator-v1",
        mode="shadow",
        existing_reservations="unchanged",
    )
    reviews = PolicyApprovalReviewService(s.service, requirements.review)
    service = PolicyPublicationService(reviews, requirements, writing_enabled=True)
    bus = CommandService(
        s.service.sessions,
        [PublishShadowPolicyCommand(service)],
        confirmation_key=SecretStr("fixture-publication-key-123456789012345"),
        clock=s.service.catalog.clock,
    )
    query = PolicyPublicationQuery(
        source=s.request.source,
        expected_source_fingerprint=s.request.expected_source_fingerprint,
        expected_requirements_fingerprint=requirements.fingerprint,
        expected_current=None,
    )
    return SimpleNamespace(
        review=r, service=service, bus=bus, actor=r.other, query=query, binding=binding
    )


def propose(p, query=None, *, key=None, review_fingerprint=None):
    query = query or p.query
    preview = p.service.preview(p.actor, query)
    request = PublishPolicy(
        **query.model_dump(mode="json"),
        expected_review_fingerprint=review_fingerprint or preview.review.fingerprint,
        reason="Explicit fixture shadow publication",
    )
    value = p.bus.execute(
        CommandContext(
            actor_id=p.actor.actor_id,
            request_id="fixture-publication",
            idempotency_key=key or str(uuid4()),
        ),
        CommandRequest(
            command="policy.publish_shadow",
            scope=GLOBAL_SCOPE,
            parameters=request.model_dump(mode="json"),
        ),
    )
    return value


def publish(p, proposal):
    return p.bus.confirm(
        p.actor, ConfirmCommand(command_id=proposal.command_id, proof=proposal.proof)
    )


def publication_counts(p):
    with p.service.sessions() as db:
        return db.scalar(select(func.count()).select_from(PolicyPublicationRow)), db.scalar(
            select(func.count())
            .select_from(DomainEvent)
            .where(DomainEvent.event_type == "policy.shadow_published")
        )


def next_source(p):
    r = p.review
    s = r.state
    catalog = s.service.catalog
    raw = catalog.exact(s.actor, s.request.source).source.model_dump(mode="json")
    raw["metadata"]["version"] = 3
    raw["spec"]["reservation"]["max_duration_seconds"] += 60
    drafts = CommandService(
        catalog.sessions,
        [RecordPolicyDraftCommand(catalog)],
        confirmation_key=SecretStr("fixture-publish-extra-source-key-123456789"),
        clock=catalog.clock,
    )
    original = drafts.execute(
        CommandContext(
            actor_id=s.actor.actor_id,
            request_id="fixture-extra-source",
            idempotency_key="third-source",
        ),
        CommandRequest(
            command="policy.record_draft",
            scope=GLOBAL_SCOPE,
            parameters={"source": raw, "reason": "Additional fixture source"},
        ),
    )
    made = drafts.confirm(
        s.actor, ConfirmCommand(command_id=original.command_id, proof=original.proof)
    )
    reference = PolicySourceReference(name=s.request.source.name, version=3)
    recording = s.recording
    query = recording.request.query.model_copy(
        update={"policy": reference, "expected_policy_fingerprint": made.result["fingerprint"]}
    )
    context = recording.service.assessments.review(s.actor, query)
    request = recording.request.model_copy(
        update={
            "query": query,
            "expected_context_fingerprint": historical_context_fingerprint(
                context, recording.service.configuration.implementation_ref
            ),
        }
    )
    proposed = recording.bus.execute(
        CommandContext(
            actor_id=s.actor.actor_id,
            request_id="fixture-extra-history",
            idempotency_key="third-history",
        ),
        CommandRequest(
            command="policy.record_historical_review",
            scope=GLOBAL_SCOPE,
            parameters=request.model_dump(mode="json"),
        ),
    )
    saved = recording.bus.confirm(
        s.actor, ConfirmCommand(command_id=proposed.command_id, proof=proposed.proof)
    )
    approval = s.request.model_copy(
        update={
            "source": reference,
            "expected_source_fingerprint": made.result["fingerprint"],
            "history": (
                s.request.history[0].model_copy(
                    update={
                        "id": UUID(saved.result["id"]),
                        "expected_fingerprint": saved.result["fingerprint"],
                    }
                ),
            ),
        }
    )
    confirm(s, pending(s, request=approval, key="third-approval"))
    return p.query.model_copy(
        update={"source": reference, "expected_source_fingerprint": made.result["fingerprint"]}
    )


def test_confirmed_shadow_publication_switch_and_rollback_keep_history_and_private_reviews(
    publication,
):
    p = publication
    proposal = propose(p)
    assert publication_counts(p) == (0, 0)
    first = publish(p, proposal)
    assert (
        first.state == "succeeded"
        and first.result["mode"] == "shadow"
        and not first.result["enforcement_performed"]
    )
    replay = publish(p, proposal)
    assert replay.duplicate and publication_counts(p) == (1, 1)
    first_ref = PublicationReference(id=first.result["id"], fingerprint=first.result["fingerprint"])
    with pytest.raises(DomainError) as stale:
        p.service.preview(p.actor, p.query)
    assert stale.value.code == "CONFLICT"
    with pytest.raises(ValidationError):
        PolicyPublicationRequirements.model_validate(
            {
                **p.service.requirements.model_dump(mode="json"),
                "mode": "enforced",
            }
        )
    third = next_source(p).model_copy(update={"expected_current": first_ref})
    second = publish(p, propose(p, third))
    second_ref = PublicationReference(
        id=second.result["id"], fingerprint=second.result["fingerprint"]
    )
    rollback = p.query.model_copy(update={"expected_current": second_ref, "rollback_to": first_ref})
    final = publish(p, propose(p, rollback))
    assert final.result["revision"] == 3 and publication_counts(p) == (3, 3)
    page = p.service.history(p.actor, p.query.source.name, limit=2)
    assert page.current.revision == 3 and page.current.action == "rollback"
    assert [item.revision for item in page.items] == [3, 2] and page.next_before_revision == 2
    older = p.service.history(p.actor, p.query.source.name, before=2)
    assert (
        older.items[0].reference == first_ref and older.current.reference == page.current.reference
    )
    raw = page.model_dump_json()
    assert all(
        secret not in raw
        for secret in (
            "PRIVATE_REVIEW_REASON",
            "quota_state",
            "window_start_at",
            "reason",
            "canonical_approval",
        )
    )


def test_publication_rechecks_approval_current_head_namespace_and_independent_permission(
    publication,
    monkeypatch,
):
    p = publication
    s = p.review.state
    assert p.service.preview(p.actor, p.query).review.outcome == "minimum_met"
    with pytest.raises(DomainError) as bad:
        publish(p, propose(p, review_fingerprint="f" * 64))
    assert bad.value.code == "CONFLICT" and publication_counts(p) == (0, 0)
    original = propose(p)
    approval = p.service.preview(p.actor, p.query).review.entries[0].approval
    from aris.modules.nova.policy_approval_schemas import RevokePolicySourceApproval

    revoke = RevokePolicySourceApproval(
        source=s.request.source,
        expected_source_fingerprint=s.request.expected_source_fingerprint,
        approval_id=approval.id,
        expected_approval_fingerprint=approval.fingerprint,
        reason="Retract before publication",
    )
    confirm(s, pending_revoke(s, revoke))
    with pytest.raises(DomainError) as revoked:
        publish(p, original)
    assert revoked.value.code == "CONFLICT" and publication_counts(p) == (0, 0)
    endorse(p.review)
    wrong = p.service.requirements.model_copy(
        update={
            "review": p.service.requirements.review.model_copy(
                update={
                    "namespace": p.service.requirements.review.namespace.model_copy(
                        update={"namespace": "TOTHER"}
                    ),
                }
            ),
        }
    )
    other = PolicyPublicationService(PolicyApprovalReviewService(s.service, wrong.review), wrong)
    with pytest.raises(DomainError) as namespace:
        other.preview(
            p.actor,
            p.query.model_copy(update={"expected_requirements_fingerprint": wrong.fingerprint}),
        )
    assert namespace.value.code == "PERMISSION_DENIED"
    expiration = propose(p)
    before = p.review.now["value"]
    original_event = p.service._event

    def expire(db, execution, value):
        original_event(db, execution, value)
        p.review.now["value"] += timedelta(seconds=s.service.requirements.validity_seconds + 1)

    with monkeypatch.context() as patch:
        patch.setattr(p.service, "_event", expire)
        with pytest.raises(DomainError) as expired:
            publish(p, expiration)
        assert expired.value.code == "CONFLICT" and publication_counts(p) == (0, 0)
    p.review.now["value"] = before
    proposal = propose(p)
    with p.service.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == p.binding))
    with pytest.raises(DomainError):
        p.service.preview(p.actor, p.query)
    with pytest.raises(DomainError) as denied:
        publish(p, proposal)
    assert denied.value.code == "PERMISSION_DENIED"
    assert publication_counts(p) == (0, 0)


def test_publication_records_are_immutable_and_nonempty_downgrade_refused(publication, monkeypatch):
    p = publication
    publish(p, propose(p))
    statements = ["UPDATE policy_publications SET revision=10", "DELETE FROM policy_publications"]
    engine = p.service.sessions.kw["bind"]
    if engine.dialect.name == "postgresql":
        statements.append("TRUNCATE policy_publications")
    for statement in statements:
        with p.service.sessions.begin() as db, pytest.raises(DBAPIError):
            db.execute(text(statement))
    monkeypatch.setenv("ARIS_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    with pytest.raises(RuntimeError, match="publication history prevents downgrade"):
        command.downgrade(Config("alembic.ini"), "0058")
    with p.service.sessions() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == SCHEMA_REVISION
    assert publication_counts(p) == (1, 1)


def test_postgresql_competing_publications_choose_one_current_revision(publication):
    p = publication
    if p.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL transaction and source locks")
    other = next_source(p)
    proposals = [propose(p), propose(p, other)]
    barrier = Barrier(2)

    def save(proposal):
        barrier.wait(timeout=3)
        try:
            return publish(p, proposal)
        except DomainError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, proposals))
    assert (
        sum(not isinstance(value, DomainError) and value.state == "succeeded" for value in results)
        == 1
    )
    assert {value.code for value in results if isinstance(value, DomainError)} <= {
        "CONFLICT",
        "RETRYABLE_DATABASE_ERROR",
    }
    assert publication_counts(p) == (1, 1)


def test_expected_predecessor_must_be_explicit_even_for_first_publication():
    with pytest.raises(ValidationError):
        PolicyPublicationQuery.model_validate(
            {
                "source": {"name": "fixture", "version": 1},
                "expected_source_fingerprint": "a" * 64,
                "expected_requirements_fingerprint": "b" * 64,
            }
        )
