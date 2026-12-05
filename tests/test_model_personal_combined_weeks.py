"""Personal cross-node summaries never borrow node-wide or another owner's authority."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, select

from aris.apps.composition.functional_reads import build_functional_reads, dispatch_functional_read
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.contracts import DomainError
from aris.intelligence.functional import bind_read_tool
from aris.intelligence.model_evidence import ModelRunDetails
from aris.intelligence.model_executor import PERSONAL_COMBINED_WEEK_INSTRUCTIONS
from aris.intelligence.model_records import ModelRunRow
from aris.intelligence.model_workspace_schemas import AskModel
from aris.interfaces.usage.combined_weekly import CombinedWeeklyQuery
from aris.interfaces.usage.personal_combined_weekly import (
    PersonalCombinedWeeklyQueries,
    PersonalCombinedWeeklySummary,
)
from aris.interfaces.usage.personal_weekly import PersonalSavedWeek
from aris.modules.lyra.usage_history import calendar_boundaries
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.vega.models import AgentMessage
from tests.test_administration import NAMESPACE
from tests.test_model_read_plans import tool_call
from tests.test_model_saved_days import no_detail_reads, own_subjects
from tests.test_model_workspace import chat, execute, members, models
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
    "members",
    "models",
]
TOOL = "lyra.reports.weekly.combined.mine"


def test_ordinary_member_combined_saved_reports_preserve_own_zero_and_published_sources(
    corrections, monkeypatch
):
    state = corrections
    sessions = state.schedules.sessions
    actors = own_subjects(sessions)
    owner = str(state.definition.calendar.owner_id)
    with sessions.begin() as db:
        second_owner = db.scalar(
            select(ExternalIdentity.user_id).where(
                ExternalIdentity.namespace == NAMESPACE.namespace,
                ExternalIdentity.external_id == "USECOND",
            )
        )
        own_permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_own"))
        all_permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
        role, calendar_role = str(uuid4()), str(uuid4())
        db.add_all(
            [
                Role(id=role, name="combined-own-" + role),
                Role(id=calendar_role, name="combined-calendar-" + calendar_role),
            ]
        )
        db.flush()
        db.add_all(
            [
                RolePermission(role_id=role, permission_id=own_permission),
                RolePermission(role_id=calendar_role, permission_id=all_permission),
            ]
        )
        bindings = {}
        for id in (owner, second_owner):
            binding = str(uuid4())
            bindings[id] = binding
            db.add(
                RoleBinding(
                    id=binding, user_id=id, role_id=role, scope_type="node", scope_id="node-b"
                )
            )
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=owner,
                role_id=calendar_role,
                scope_type="node",
                scope_id="node-b",
            )
        )
    actor, ordinary = actors[owner], actors[second_owner]
    second_input = state.definition.model_dump(mode="json")
    second_input["calendar"]["scope"]["id"] = "node-b"
    second_input["configuration"]["trace"].update(
        agent_id="agent-b", node_id="node-b", consumer_id="personal-combined-b"
    )
    second = CoverageScheduleDefinition.model_validate(second_input)
    state.schedules.select(CONTEXT, second)
    reader = CoverageScheduleReader(
        sessions,
        (state.definition.id, second.id),
        clock=state.schedules.clock,
        include_node_for_personal=True,
    )
    service = PersonalCombinedWeeklyQueries(sessions, NAMESPACE, ("node-a", "node-b"), reader)
    query = CombinedWeeklyQuery(node_ids=("node-a", "node-b"), week=state.original.week)
    with sessions() as db:
        for permission, scope in (
            ("usage.read_all", AccessScope(type="node", id="node-a")),
            ("identity.manage", AccessScope(type="global", id="*")),
        ):
            with pytest.raises(DomainError):
                reader.access.require_in_transaction(
                    db, AccessRequest(user_id=second_owner, permission=permission, scope=scope)
                )
    first = service.mine(actor, query)
    empty = service.mine(ordinary, query)
    missing = service.mine(
        ordinary, query.model_copy(update={"week": query.week - timedelta(days=7)})
    )
    assert first.state == empty.state == "partially_saved"
    assert first.recorded_microseconds > 0 and empty.recorded_microseconds == 0
    assert empty.nodes[0].state == "saved" and empty.nodes[0].report.recorded_microseconds == 0
    assert empty.nodes[1].state == "not_saved" and empty.nodes[1].report is None
    assert missing.state == "not_saved" and missing.recorded_microseconds is None
    assert missing.nodes[0].report is missing.nodes[1].report is None
    assert empty.total_usage_microseconds is empty.session_microseconds is None
    assert owner not in empty.model_dump_json() and "owner_id" not in empty.model_dump_json()
    assert "durations" not in empty.model_dump_json() and "users" not in empty.model_dump_json()
    add_usage(state, query.week)
    work = ready(state, prepare(state, query.week).result["work_id"])
    assert service.mine(actor, query).nodes[0].report.version == first.nodes[0].report.version
    publication = publish(state, "use_revision", work=work)
    revised = service.mine(actor, query)
    assert revised.nodes[0].report.version.reference == publication.reference
    assert revised.recorded_microseconds > first.recorded_microseconds
    with sessions.begin() as db:
        db.execute(delete(AgentMessage))
    statements, check = no_detail_reads(sessions)
    engine = sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", check)
    try:
        current = service.mine(ordinary, query)
        assert (
            current.recorded_microseconds == 0
            and current.nodes[0].report.version.reference == publication.reference
        )
    finally:
        event.remove(engine, "before_cursor_execute", check)
    assert statements
    runtime = build_functional_reads(personal_combined_weekly_reports=service)
    assert dispatch_functional_read(
        runtime,
        ordinary,
        {"intent": "personal_combined_weekly_report", **query.model_dump(mode="json")},
    ).facts == current.model_dump(mode="json")
    for extra in ({"owner_id": owner}, {"mode": "node"}, {"id": str(state.original.id)}):
        with pytest.raises(DomainError) as invalid:
            dispatch_functional_read(
                runtime,
                ordinary,
                {
                    "intent": "personal_combined_weekly_report",
                    **query.model_dump(mode="json"),
                    **extra,
                },
            )
        assert invalid.value.status == 422
    original_daily = reader.daily_usage_in_transaction
    require = reader.access.require_in_transaction
    finished = False
    with monkeypatch.context() as patch:

        def daily(*args, **kwargs):
            nonlocal finished
            result = original_daily(*args, **kwargs)
            finished = True
            return result

        def revoke_after_read(db, request):
            if finished and request.permission == "usage.read_own" and request.scope.id == "node-b":
                raise DomainError(
                    "PERMISSION_DENIED", "Fixture own access changed after first node", 403
                )
            return require(db, request)

        patch.setattr(reader, "daily_usage_in_transaction", daily)
        patch.setattr(reader.access, "require_in_transaction", revoke_after_read)
        with pytest.raises(DomainError) as late:
            service.mine(ordinary, query)
        assert late.value.status == 403 and finished
    with sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == bindings[second_owner]))
    with pytest.raises(DomainError) as revoked:
        service.mine(ordinary, query)
    assert revoked.value.status == 403


def test_model_combined_personal_week_keeps_only_current_owners_saved_context(models):
    m, requests = models, []
    day = m.clock[0].date() - timedelta(days=m.clock[0].weekday() + 7)
    from datetime import UTC, datetime

    start = datetime.combine(day, datetime.min.time(), UTC)
    report_id = uuid4()
    report = PersonalSavedWeek(
        id=report_id,
        original={"id": report_id, "fingerprint": "a" * 64},
        version={"source": "original"},
        timezone="UTC",
        start_at=start,
        end_at=start + timedelta(days=7),
        saved_at=m.clock[0],
        coverage="partial",
        recorded_microseconds=0,
        total_usage_microseconds=None,
        retained_gap_microseconds=None,
        session_microseconds=None,
        node_sampling_coverage=None,
        days=tuple(
            {
                "day": day + timedelta(days=index),
                "available": True,
                "coverage": "partial",
                "recorded_microseconds": 0,
                "retained_gap_microseconds": None,
                "session_microseconds": None,
            }
            for index in range(7)
        ),
    )
    summary = PersonalCombinedWeeklySummary(
        node_ids=("node-a", "node-b"),
        week=day,
        state="partially_saved",
        nodes=(
            {"node_id": "node-a", "state": "saved", "report": report},
            {"node_id": "node-b", "state": "not_saved", "report": None},
        ),
        timezone="UTC",
        recorded_microseconds=0,
        total_usage_microseconds=None,
        retained_gap_microseconds=None,
        gap_scope="not_assessed",
        session_microseconds=None,
        read_at=m.clock[0],
    )
    bounds = calendar_boundaries(day, day + timedelta(days=6), "America/New_York")
    different_calendar = report.model_copy(
        update={
            "timezone": "America/New_York",
            "start_at": bounds[0],
            "end_at": bounds[-1],
        }
    )
    with pytest.raises(ValidationError, match="calendars"):
        PersonalCombinedWeeklySummary.model_validate(
            {
                **summary.model_dump(mode="json"),
                "state": "saved",
                "nodes": [
                    summary.nodes[0].model_dump(mode="json"),
                    {
                        "node_id": "node-b",
                        "state": "saved",
                        "report": different_calendar.model_dump(mode="json"),
                    },
                ],
            }
        )

    def read(actor, query):
        assert actor.subject == m.member_actor.subject and query.node_ids == summary.node_ids
        return summary

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert PERSONAL_COMBINED_WEEK_INSTRUCTIONS.strip() in body["messages"][0]["content"]
        if len(requests) == 1:
            return tool_call(
                TOOL.replace(".", "_"), {"node_ids": ["node-a", "node-b"], "week": day.isoformat()}
            )
        assert json.loads(body["messages"][-1]["content"])["facts"] == summary.model_dump(
            mode="json"
        )
        return httpx.Response(
            200,
            json=chat(
                "Your saved portion is zero; node-b is not saved and complete use is unknown."
            ),
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="My saved use on these two nodes",
                purpose="lyra",
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        await runner.wait(view.id)
        result = m.service.read_run(m.member_actor, view.id)
        assert result.state == "completed" and len(result.evidence) == 1
        assert result.evidence[0].facts == summary.model_dump(mode="json")
        with m.service.sessions() as db:
            saved = ModelRunDetails.model_validate_json(
                db.get(ModelRunRow, str(view.id)).result_details
            )
            assert saved.node_report_scopes == (), "Own data must not require admin access"
        with pytest.raises(DomainError) as other:
            m.service.read_run(m.actor, view.id)
        assert other.value.status == 404

    asyncio.run(
        execute(
            m,
            run,
            respond,
            tools=(bind_read_tool(TOOL, CombinedWeeklyQuery, PersonalCombinedWeeklySummary, read),),
        )
    )
    assert len(requests) == 2
