from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import RoleBinding
from aris.core.commands.schemas import CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent
from aris.modules.nova.availability_schemas import BasicReservationRules
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.nova.current_policy_usage import CurrentUsageNode
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.policy_enforcement_commands import ConfigurePolicyEnforcementCommand
from aris.modules.nova.policy_enforcement_models import PolicyEnforcementRow
from aris.modules.nova.policy_enforcement_schemas import (
    ENFORCEMENT_IMPLEMENTATION,
    ConfigurePolicyEnforcement,
    PolicyEnforcementQuery,
    PolicyEnforcementRequirements,
    PolicyEnforcementRuntime,
)
from aris.modules.nova.policy_enforcement_service import PolicyEnforcementService
from aris.modules.nova.report_calendar import WeeklyReportPlan
from tests.test_policy_publications import (
    adjustments,
    admin_state,
    approval,
    approval_review,
    catalog_state,
    closed,
    command_state,
    coverage,
    derivations,
    evidence,
    history_state,
    history_surface,
    ledger,
    propose,
    publication,
    publication_counts,
    publish,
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
    "publication",
    "recording",
    "review_surface",
    "windows",
]


def enforcer(p, coverage, *, fallback_rules=None):
    assert publish(p, propose(p)).state == "succeeded"
    shadow = p.service.history(p.actor, p.query.source.name).current
    source = p.service.catalog.exact(p.actor, shadow.source).source
    config = coverage.service.configuration.model_copy(
        update={"method": "indexed_sampled_residency_edges"}
    )
    day = p.service.catalog.clock().astimezone(ZoneInfo(source.spec.timezone)).date()
    schedule = CoverageScheduleDefinition(
        calendar=WeeklyReportPlan(
            namespace="fixture-formal-coverage",
            report_type="usage.node",
            owner_id=p.actor.actor_id,
            scope={"type": "node", "id": config.trace.node_id},
            timezone=source.spec.timezone,
            first_week=day - timedelta(days=day.weekday()),
        ),
        configuration=config,
        daily_rollups=True,
        session_occupancy=True,
    )
    runtime = PolicyEnforcementRuntime(
        namespace=p.service.requirements.review.namespace,
        name=source.metadata.name,
        implementation_ref=ENFORCEMENT_IMPLEMENTATION,
        rules=fallback_rules or BasicReservationRules(**source.spec.reservation.model_dump()),
        nodes=(
            CurrentUsageNode(
                node_id=config.trace.node_id,
                expected_timing_fingerprint=config.recording.timing_fingerprint,
                expected_posting_configuration_fingerprint=config.recording.fingerprint,
                expected_coverage_configuration_fingerprint=config.fingerprint,
                coverage_schedule=schedule,
            ),
        ),
    )
    requirements = PolicyEnforcementRequirements(
        review=p.service.requirements.review, runtime=runtime
    )
    service = PolicyEnforcementService(p.service, requirements, writing_enabled=True)
    bus = CommandService(
        service.sessions,
        [ConfigurePolicyEnforcementCommand(service)],
        confirmation_key=SecretStr("fixture-formal-source-key-123456789012345"),
        clock=p.service.catalog.clock,
    )
    query = PolicyEnforcementQuery(
        name=runtime.name,
        enabled=True,
        expected_requirements_fingerprint=requirements.fingerprint,
        expected_current=None,
        source=shadow.source,
        expected_source_fingerprint=shadow.source_fingerprint,
        expected_shadow=shadow.reference,
        quota_period_basis="reservation_start_week",
    )
    return SimpleNamespace(p=p, service=service, bus=bus, query=query, shadow=shadow)


def waiting(f, query=None):
    query = query or f.query
    preview = f.service.preview(f.p.actor, query)
    change = ConfigurePolicyEnforcement(
        **query.model_dump(mode="json"),
        expected_review_fingerprint=preview.review.fingerprint if preview.review else None,
    )
    return f.bus.execute(
        CommandContext(
            actor_id=f.p.actor.actor_id, request_id="formal-fixture", idempotency_key=str(uuid4())
        ),
        CommandRequest(
            command="policy.configure_enforcement",
            scope=GLOBAL_SCOPE,
            parameters=change.model_dump(mode="json"),
        ),
    )


def confirmed(f, proposal):
    return f.bus.confirm(
        f.p.actor, ConfirmCommand(command_id=proposal.command_id, proof=proposal.proof)
    )


def counts(f):
    with f.service.sessions() as db:
        return db.scalar(select(func.count()).select_from(PolicyEnforcementRow)), db.scalar(
            select(func.count())
            .select_from(DomainEvent)
            .where(DomainEvent.event_type == "policy.enforcement_changed")
        )


def test_formal_selection_requires_confirmation_and_keeps_shadow_and_history_separate(
    publication, coverage
):
    f = enforcer(publication, coverage)
    assert f.service.history(f.p.actor, f.query.name).current is None
    proposal = waiting(f)
    assert counts(f) == (0, 0)
    done = confirmed(f, proposal)
    assert done.state == "succeeded" and done.result["mode"] == "enforced"
    assert confirmed(f, proposal).duplicate and counts(f) == (1, 1)
    first = f.service.history(f.p.actor, f.query.name).current
    assert first.enabled and first.quota_period_basis == "reservation_start_week"
    assert f.p.service.history(f.p.actor, f.query.name).current == f.shadow
    assert publication_counts(f.p) == (1, 1)
    disable = PolicyEnforcementQuery(
        name=f.query.name,
        enabled=False,
        expected_requirements_fingerprint=f.service.requirements.fingerprint,
        expected_current=first.reference,
    )
    stopped = confirmed(f, waiting(f, disable))
    assert stopped.state == "succeeded" and not stopped.result["enabled"]
    current = f.service.history(f.p.actor, f.query.name).current
    assert current.revision == 2 and not current.enabled and current.previous == first.reference
    with pytest.raises(DomainError) as stale:
        f.service.preview(f.p.actor, f.query)
    assert stale.value.code == "CONFLICT"
    again = f.query.model_copy(update={"expected_current": current.reference})
    assert confirmed(f, waiting(f, again)).state == "succeeded"
    page = f.service.history(f.p.actor, f.query.name, limit=2)
    assert [v.enabled for v in page.items] == [True, False] and page.next_before_revision == 2
    assert (
        f.service.history(f.p.actor, f.query.name, before=2).items[0].reference == first.reference
    )
    assert counts(f) == (3, 3)
    with pytest.raises(DomainError) as denied:
        f.service.history(f.p.review.state.actor, f.query.name)
    assert denied.value.code == "PERMISSION_DENIED"
    with pytest.raises(ValidationError):
        PolicyEnforcementQuery.model_validate({**f.query.model_dump(), "quota_period_basis": None})


def test_formal_source_rechecks_current_review_capability_and_publisher(
    publication, coverage, monkeypatch
):
    f = enforcer(publication, coverage)
    original = f.service._event
    before = f.p.review.now["value"]

    def expired(db, execution, value):
        original(db, execution, value)
        f.p.review.now["value"] += timedelta(
            seconds=f.p.review.state.service.requirements.validity_seconds + 1
        )

    proposal = waiting(f)
    with monkeypatch.context() as patch:
        patch.setattr(f.service, "_event", expired)
        with pytest.raises(DomainError) as error:
            confirmed(f, proposal)
        assert error.value.code == "CONFLICT" and counts(f) == (0, 0)
    f.p.review.now["value"] = before
    runtime = f.service.requirements.runtime
    changed = runtime.model_copy(
        update={
            "rules": runtime.rules.model_copy(
                update={"min_notice_seconds": runtime.rules.min_notice_seconds + 1}
            )
        }
    )
    requirements = f.service.requirements.model_copy(update={"runtime": changed})
    alternative = PolicyEnforcementService(f.p.service, requirements)
    # Static fallback parameters are not the rules of a separately reviewed source.
    allowed = alternative.preview(
        f.p.actor,
        f.query.model_copy(update={"expected_requirements_fingerprint": requirements.fingerprint}),
    )
    assert allowed.source_id is not None and allowed.current is None
    proposal = waiting(f)
    with f.service.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == f.p.binding))
    with pytest.raises(DomainError) as denied:
        confirmed(f, proposal)
    assert denied.value.code == "PERMISSION_DENIED" and counts(f) == (0, 0)


def test_formal_policy_postgres_compare_and_select_has_only_one_winner(publication, coverage):
    f = enforcer(publication, coverage)
    if f.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires actual formal selection channel locks")
    proposals = (waiting(f), waiting(f))
    ready = Barrier(2)

    def choose(proposal):
        ready.wait(timeout=5)
        try:
            return confirmed(f, proposal).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(choose, proposals))
    assert sorted(result) == ["CONFLICT", "succeeded"]
    assert counts(f) == (1, 1)


def test_formal_policy_database_rejects_rewrites_and_nullable_enabled_source(publication, coverage):
    f = enforcer(publication, coverage)
    assert confirmed(f, waiting(f)).state == "succeeded"
    engine = f.service.sessions.kw["bind"]
    with f.service.sessions() as db:
        row = dict(db.execute(select(*PolicyEnforcementRow.__table__.c)).mappings().one())
    for mutation in (
        update(PolicyEnforcementRow).values(enabled=False),
        delete(PolicyEnforcementRow),
        *((text("TRUNCATE policy_enforcements"),) if engine.dialect.name == "postgresql" else ()),
    ):
        with f.service.sessions.begin() as db:
            with pytest.raises(DBAPIError), db.begin_nested():
                db.execute(mutation)
    probe = {
        **row,
        "id": str(uuid4()),
        "namespace": "fixture-null-source-probe",
        "source_version": None,
    }
    with f.service.sessions.begin() as db:
        with pytest.raises(DBAPIError) as invalid, db.begin_nested():
            db.execute(insert(PolicyEnforcementRow).values(**probe))
        if engine.dialect.name == "postgresql":
            assert invalid.value.orig.diag.constraint_name == "ck_policy_enforcement_source"
        else:
            assert "ck_policy_enforcement_source" in str(invalid.value)
    assert counts(f) == (1, 1)
