"""Cross-node assistant reads keep original selected reports and every node's authority."""

from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, select

from aris.apps.composition.functional_reads import build_functional_reads, dispatch_functional_read
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.contracts import DomainError
from aris.interfaces.usage.combined_weekly import (
    CombinedWeeklyQueries,
    CombinedWeeklyQuery,
    CombinedWeeklySummary,
)
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.vega.models import AgentMessage
from tests.test_administration import NAMESPACE
from tests.test_model_node_days import admin_access
from tests.test_model_saved_days import no_detail_reads
from tests.test_report_corrections import (
    add_usage,
    admin_state,
    corrections,
    derivations,
    history_state,
    ledger,
    partition_recording,
    prepare,
    publish,
    ready,
)
from tests.test_weekly_coverage_schedule import CONTEXT

__all__ = [
    "admin_state",
    "corrections",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
]


def test_combined_saved_reports_preserve_missing_nodes_versions_and_all_permissions(
    corrections, monkeypatch
):
    state = corrections
    sessions = state.schedules.sessions
    second_input = state.definition.model_dump(mode="json")
    second_input["calendar"]["scope"]["id"] = "node-b"
    second_input["configuration"]["trace"].update(
        agent_id="agent-b", node_id="node-b", consumer_id="combined-node-b"
    )
    second = CoverageScheduleDefinition.model_validate(second_input)
    with sessions.begin() as db:
        owner_role = str(uuid4())
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
        db.add(Role(id=owner_role, name="combined-calendar-owner-" + owner_role))
        db.flush()
        db.add(RolePermission(role_id=owner_role, permission_id=permission))
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(state.definition.calendar.owner_id),
                role_id=owner_role,
                scope_type="node",
                scope_id="node-b",
            )
        )
    assert state.schedules.select(CONTEXT, second) is not None
    reader = CoverageScheduleReader(
        sessions, (state.definition.id, second.id), clock=state.schedules.clock
    )
    service = CombinedWeeklyQueries(sessions, NAMESPACE, ("node-a", "node-b"), reader)
    actor, member, _ = admin_access(sessions)
    query = CombinedWeeklyQuery(node_ids=("node-b", "node-a"), week=state.original.week)
    assert query.node_ids == ("node-a", "node-b")
    with pytest.raises(ValidationError):
        CombinedWeeklyQuery(node_ids=("node-a", "node-a"), week=query.week)
    with pytest.raises(ValidationError):
        CombinedWeeklyQuery(node_ids=("node-a", "node-b"), week=query.week + timedelta(days=1))
    reads = []
    original = reader.combined_report_in_transaction

    def read(*args, **kwargs):
        reads.append(kwargs["node_ids"])
        return original(*args, **kwargs)

    monkeypatch.setattr(reader, "combined_report_in_transaction", read)
    for current in (member, actor):
        with pytest.raises(DomainError) as denied:
            service.read(current, query)
        assert denied.value.status == 403
    assert not reads, "All nodes must be authorized before reading any report"
    role, grant = str(uuid4()), str(uuid4())
    with sessions.begin() as db:
        admin = db.scalar(
            select(ExternalIdentity.user_id).where(
                ExternalIdentity.external_id == actor.subject.external_id,
                ExternalIdentity.namespace == NAMESPACE.namespace,
            )
        )
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
        db.add(Role(id=role, name="combined-node-access-" + role))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(
            RoleBinding(id=grant, user_id=admin, role_id=role, scope_type="node", scope_id="node-b")
        )
    statements, check = no_detail_reads(sessions)
    engine = sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", check)
    try:
        partial = service.read(actor, query)
        missing = service.read(
            actor, query.model_copy(update={"week": query.week - timedelta(days=7)})
        )
    finally:
        event.remove(engine, "before_cursor_execute", check)
    assert statements and partial.state == "partially_saved"
    assert (
        partial.report.nodes[1].coverage == "missing"
        and partial.report.nodes[1].verified_usage_microseconds is None
    )
    assert partial.report.nodes[0].report_id == state.original.id
    assert (
        partial.report.verified_usage_microseconds
        == state.original.report.verified_usage_microseconds
    )
    assert partial.report.total_usage_microseconds is None and partial.session_microseconds is None
    assert missing.state == "not_saved" and missing.report is None
    assert missing.session_microseconds is None and missing.gap_scope == "not_assessed"
    with pytest.raises(ValidationError):
        CombinedWeeklySummary.model_validate({**partial.model_dump(mode="json"), "state": "saved"})
    runtime = build_functional_reads(combined_weekly_reports=service)
    value = dispatch_functional_read(
        runtime, actor, {"intent": "combined_weekly_report", **query.model_dump(mode="json")}
    )
    assert value.facts == partial.model_dump(mode="json")
    from aris.intelligence.model_evidence import ModelReadEvidence
    from aris.intelligence.node_report_access import captured_node_reports

    evidence = ModelReadEvidence(
        id=uuid4(),
        tool=value.tool,
        role_id=value.role_id,
        read_at=partial.read_at,
        facts=value.facts,
    )
    assert captured_node_reports((evidence,)) == ("node-a", "node-b"), (
        "Missing nodes retain their permission obligations"
    )
    for extra in ({"owner_id": str(uuid4())}, {"mode": "mine"}, {"timezone": "UTC"}):
        with pytest.raises(DomainError) as invalid:
            dispatch_functional_read(
                runtime,
                actor,
                {"intent": "combined_weekly_report", **query.model_dump(mode="json"), **extra},
            )
        assert invalid.value.status == 422
    with pytest.raises(DomainError) as unknown:
        service.read(actor, query.model_copy(update={"node_ids": ("node-a", "node-c")}))
    assert unknown.value.status == 403
    # Finish the existing synthetic revision before removing its original fixture samples.
    add_usage(state, query.week)
    work = ready(state, prepare(state, query.week).result["work_id"])
    assert service.read(actor, query).report.fingerprint == partial.report.fingerprint
    publication = publish(state, "use_revision", work=work)
    revised = service.read(actor, query)
    assert revised.report.nodes[0].report_id == publication.reference.id
    assert revised.report.nodes[0].report_fingerprint == publication.reference.fingerprint
    assert revised.report.verified_usage_microseconds > partial.report.verified_usage_microseconds
    assert revised.report.nodes[1].coverage == "missing" and revised.state == "partially_saved"
    with sessions.begin() as db:
        db.execute(delete(AgentMessage))
    event.listen(engine, "before_cursor_execute", check)
    try:
        assert service.read(actor, query) == revised
    finally:
        event.remove(engine, "before_cursor_execute", check)
    # A changed backend source cannot pass through as a valid combined calendar.
    with monkeypatch.context() as patch:

        def wrong_week(*args, **kwargs):
            return original(*args, **kwargs).model_copy(
                update={"week": query.week + timedelta(days=7)}
            )

        patch.setattr(reader, "combined_report_in_transaction", wrong_week)
        with pytest.raises(DomainError) as broken:
            service.read(actor, query)
        assert broken.value.status == 503
    finished = False
    require = reader.access.require_in_transaction
    with monkeypatch.context() as patch:

        def captured(*args, **kwargs):
            nonlocal finished
            result = original(*args, **kwargs)
            finished = True
            return result

        def revoke_after_read(db, request):
            if finished and request.permission == "usage.read_all" and request.scope.id == "node-b":
                raise DomainError(
                    "PERMISSION_DENIED", "Fixture missing-node access revoked after read", 403
                )
            return require(db, request)

        patch.setattr(reader, "combined_report_in_transaction", captured)
        patch.setattr(reader.access, "require_in_transaction", revoke_after_read)
        with pytest.raises(DomainError) as late:
            service.read(actor, query)
        assert late.value.status == 403 and finished
    with sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == grant))
    before = len(reads)
    with pytest.raises(DomainError) as revoked:
        service.read(actor, query)
    assert revoked.value.status == 403 and len(reads) == before
