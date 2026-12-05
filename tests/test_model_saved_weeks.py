"""Saved personal reports stay version-bound, private and independent of expired raw data."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, event, select

from aris.apps.composition.functional_reads import build_functional_reads, dispatch_functional_read
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.conversation_purpose import allows_tool
from aris.intelligence.functional import ReadToolCall, bind_read_tool
from aris.intelligence.model_executor import SAVED_WEEK_INSTRUCTIONS
from aris.intelligence.model_workspace_schemas import AskModel
from aris.interfaces.usage.personal_weekly import (
    PersonalWeeklyQueries,
    PersonalWeeklyQuery,
    PersonalWeeklySummary,
)
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.vega.models import AgentMessage
from aris.plugins.builtins import build_builtin_host
from aris.plugins.host import RunReadWorkflow
from tests.test_administration import NAMESPACE
from tests.test_model_read_plans import tool_call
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
TOOL = "lyra.reports.weekly.mine"


def test_saved_week_uses_published_own_totals_without_raw_data_and_rechecks_permission(
    corrections, monkeypatch
):
    state = corrections
    sessions = state.schedules.sessions
    owner = str(state.definition.calendar.owner_id)
    with sessions.begin() as db:
        identities = {
            row.external_id: row
            for row in db.scalars(select(ExternalIdentity))
            if row.namespace == NAMESPACE.namespace
        }
        second = identities["USECOND"].user_id
        role = str(uuid4())
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_own"))
        assert permission is not None
        db.add(Role(id=role, name="saved-week-fixture-" + role))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        for user in (owner, second):
            db.add(
                RoleBinding(
                    id=str(uuid4()),
                    user_id=user,
                    role_id=role,
                    scope_type="node",
                    scope_id="node-a",
                )
            )
        subjects = {
            row.user_id: ExternalSubject(
                provider=row.provider, namespace=row.namespace, external_id=row.external_id
            )
            for row in identities.values()
        }
    actor = ExternalCommandActor(subject=subjects[owner], request_id="saved-week-owner")
    member = ExternalCommandActor(subject=subjects[second], request_id="saved-week-second")
    reader = CoverageScheduleReader(
        sessions,
        (state.definition.id,),
        clock=state.schedules.clock,
        include_node_for_personal=True,
    )
    queries = PersonalWeeklyQueries(sessions, NAMESPACE, ("node-a",), reader)
    query = PersonalWeeklyQuery(node_id="node-a", week=state.original.week)
    first = queries.mine(actor, query)
    assert first.state == "saved" and first.report.recorded_microseconds > 0
    assert (
        first.report.version.source == "original" and first.report.total_usage_microseconds is None
    )
    assert len(first.report.days) == 7 and not first.quota_usage_available
    day = state.original.week
    add_usage(state, day)
    pending = prepare(state, day)
    work = ready(state, pending.result["work_id"])
    publication = publish(state, "use_revision", work=work)
    current = queries.mine(actor, query)
    assert current.report.version.reference == publication.reference
    assert current.report.recorded_microseconds > first.report.recorded_microseconds
    assert first.report.version.source == "original", (
        "Captured reports never mutate after publication"
    )

    with sessions.begin() as db:
        db.execute(delete(AgentMessage))
    seen = []

    def saved_only(conn, cursor, sql, *args):
        seen.append(sql)
        assert not any(
            name in sql.lower()
            for name in ("agent_messages", "usage_ledger_entries", "usage_window_snapshots")
        ), sql
        assert sql.lstrip().split(maxsplit=1)[0].upper() in {"SELECT", "BEGIN", "SET"}

    engine = sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", saved_only)
    try:
        actual = queries.mine(actor, query)
        empty = queries.mine(member, query)
        missing = queries.mine(actor, query.model_copy(update={"week": day - timedelta(days=7)}))
    finally:
        event.remove(engine, "before_cursor_execute", saved_only)
    assert actual == current and seen
    assert empty.state == "saved" and empty.report.recorded_microseconds == 0
    assert empty.report.total_usage_microseconds is None
    assert missing.state == "not_saved" and missing.report is None
    assert owner not in empty.model_dump_json() and "durations" not in actual.model_dump_json()
    runtime = build_functional_reads(weekly_reports=queries)
    fact = dispatch_functional_read(
        runtime, member, {"intent": "personal_weekly_report", **query.model_dump(mode="json")}
    )
    assert fact.facts == empty.model_dump(mode="json")
    host = build_builtin_host(runtime)
    description = next(
        item
        for item in host.catalog().workflows
        if item.manifest.plugin_id == "plugin.aris.personal_saved_week"
    )
    parameters = {"node_id": "node-a", "week": query.week.isoformat()}
    workflow = RunReadWorkflow(
        plugin_id=description.manifest.plugin_id,
        version=description.manifest.version,
        fingerprint=description.fingerprint,
        parameters=parameters,
    )
    event.listen(engine, "before_cursor_execute", saved_only)
    try:
        captured = host.execute(member, workflow)
    finally:
        event.remove(engine, "before_cursor_execute", saved_only)
    assert captured.attempted_calls == 1 and captured.state == "completed"
    assert captured.tasks[0].fact.facts == empty.model_dump(mode="json")
    with pytest.raises(DomainError):
        host.prepare(workflow.model_copy(update={"parameters": {**parameters, "owner_id": owner}}))
    assert not build_builtin_host(build_functional_reads()).catalog().workflows
    for injection in ({"owner_id": owner}, {"mode": "node"}, {"id": str(state.original.id)}):
        with pytest.raises(DomainError) as invalid:
            dispatch_functional_read(
                runtime,
                member,
                {"intent": "personal_weekly_report", **query.model_dump(mode="json"), **injection},
            )
        assert invalid.value.status == 422
    for source in ("vega", "nova", "aris_orchestrator"):
        with pytest.raises(DomainError):
            runtime.open_session(source, member).invoke(
                ReadToolCall(name=TOOL, arguments=query.model_dump(mode="json"))
            )
    assert not build_functional_reads().manifest("lyra").tools
    with pytest.raises(DomainError):
        queries.mine(member, query.model_copy(update={"node_id": "node-b"}))
    with sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == second))
    with pytest.raises(DomainError) as revoked:
        queries.mine(member, query)
    assert revoked.value.status == 403
    denied = host.execute(member, workflow)
    assert denied.tasks[0].state == "access_denied" and denied.tasks[0].fact is None
    original_daily = reader.daily_usage_in_transaction
    original_require = reader.access.require_in_transaction
    finished = False

    def daily(*args, **kwargs):
        nonlocal finished
        result = original_daily(*args, **kwargs)
        assert kwargs["version"] == current.report.version
        finished = True
        return result

    def require(*args, **kwargs):
        if finished:
            raise DomainError(
                "PERMISSION_DENIED", "Fixture permission changed after source read", 403
            )
        return original_require(*args, **kwargs)

    monkeypatch.setattr(reader, "daily_usage_in_transaction", daily)
    monkeypatch.setattr(reader.access, "require_in_transaction", require)
    with pytest.raises(DomainError) as late:
        queries.mine(actor, query)
    assert late.value.status == 403


def test_executor_keeps_saved_week_evidence_and_scope_without_creating_or_sending_reports(models):
    m, requests, reads = models, [], []
    from datetime import date

    value = PersonalWeeklySummary(
        node_id="node-a", week=date(2026, 11, 9), state="not_saved", report=None, read_at=m.clock[0]
    )

    def read(actor, query):
        assert actor.subject == m.member_actor.subject and query.week == value.week
        reads.append(query)
        return value

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert SAVED_WEEK_INSTRUCTIONS.strip() in body["messages"][0]["content"]
        if len(requests) == 1:
            assert {row["function"]["name"] for row in body["tools"]} == {TOOL.replace(".", "_")}
            return tool_call(TOOL.replace(".", "_"), {"node_id": "node-a", "week": "2026-11-09"})
        source = json.loads(body["messages"][-1]["content"])
        assert source["facts"] == value.model_dump(mode="json")
        return httpx.Response(
            200, json=chat("That week has no saved report; this does not mean zero use.")
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Read my saved week",
                purpose="lyra",
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        await runner.wait(view.id)
        result = m.service.read_run(m.member_actor, view.id)
        assert result.state == "completed" and len(result.evidence) == 1
        assert result.evidence[0].tool == TOOL and result.evidence[0].facts == value.model_dump(
            mode="json"
        )
        assert (
            m.service.conversation_usage(m.member_actor, view.conversation_id).totals.attempts == 2
        )
        with pytest.raises(DomainError) as denied:
            m.service.read_run(m.actor, view.id)
        assert denied.value.status == 404

    asyncio.run(
        execute(
            m,
            run,
            respond,
            tools=(bind_read_tool(TOOL, PersonalWeeklyQuery, PersonalWeeklySummary, read),),
        )
    )
    assert len(reads) == 1 and len(requests) == 2
    assert all(allows_tool(purpose, TOOL) for purpose in ("lyra", "resources"))
    assert not any(allows_tool(purpose, TOOL) for purpose in ("chat", "vega", "nova"))
