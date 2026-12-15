"""Monthly model facts share the saved web result and never ask for raw history."""

import asyncio
import json
from datetime import date, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event

from aris.apps.composition.functional_reads import build_functional_reads, dispatch_functional_read
from aris.core.contracts import DomainError
from aris.intelligence.conversation_purpose import allows_tool
from aris.intelligence.functional import ReadToolCall, bind_read_tool
from aris.intelligence.model_executor import SAVED_MONTH_INSTRUCTIONS
from aris.intelligence.model_workspace_schemas import AskModel
from aris.interfaces.usage.monthly_service import MonthlyUsageSummary, PersonalMonthlyQuery
from aris.interfaces.usage.personal_monthly import PersonalMonthlyQueries, PersonalMonthlySummary
from tests.test_administration import NAMESPACE
from tests.test_model_read_plans import tool_call
from tests.test_model_saved_days import no_detail_reads, own_subjects
from tests.test_model_workspace import chat, execute, members, models
from tests.test_monthly_usage import fixture_surface
from tests.test_report_corrections import (
    admin_state,
    corrections,
    derivations,
    history_state,
    ledger,
    partition_recording,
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
TOOL = "lyra.reports.monthly.mine"


def test_personal_month_tool_reuses_saved_calendar_and_refuses_broader_scope(corrections):
    state = corrections
    surface, _, query, _ = fixture_surface(state)
    subjects = own_subjects(state.schedules.sessions)
    actor = subjects[str(state.definition.calendar.owner_id)]
    other = next(value for value in subjects.values() if value != actor)
    queries = PersonalMonthlyQueries(
        state.schedules.sessions, NAMESPACE, ("node-a",), surface.coverage_plans
    )
    runtime = build_functional_reads(monthly_reports=queries)
    arguments = {"node_id": "node-a", "month": query.month.isoformat()}
    seen, guard = no_detail_reads(state.schedules.sessions)
    engine = state.schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", guard)
    try:
        own = runtime.open_session("lyra", actor).invoke(
            ReadToolCall(name=TOOL, arguments=arguments)
        )
        empty = dispatch_functional_read(
            runtime, other, {"intent": "personal_monthly_report", **arguments}
        )
        assert own.facts["saved_days"] == empty.facts["saved_days"] == 7
        assert own.facts["recorded_microseconds"] > 0 and empty.facts["recorded_microseconds"] == 0
        assert empty.facts["days"][0]["recorded_microseconds"] is None
        assert all("owner_id" not in row for row in own.facts["days"])
        assert len(json.dumps(own.facts, ensure_ascii=False).encode()) < 12000
        assert all("snapshot_id" not in row and "original" not in row for row in own.facts["days"])
        for role in ("vega", "nova", "aris_orchestrator"):
            with pytest.raises(DomainError):
                runtime.open_session(role, other).invoke(
                    ReadToolCall(name=TOOL, arguments=arguments)
                )
        for extra in (
            {"mode": "node"},
            {"owner_id": str(state.actor.actor_id)},
            {"timezone": "UTC"},
            {"expected_fingerprint": "a" * 64},
            {"month": "2026-11-02"},
        ):
            with pytest.raises(DomainError) as denied:
                dispatch_functional_read(
                    runtime, other, {"intent": "personal_monthly_report", **arguments, **extra}
                )
            assert denied.value.status == 422
        for changed in ({"node_id": "node-b"},):
            with pytest.raises(DomainError) as denied:
                queries.mine(other, PersonalMonthlyQuery(**{**arguments, **changed}))
            assert denied.value.status == 403
        wrong = other.model_copy(
            update={"subject": other.subject.model_copy(update={"namespace": "UNRELATED"})}
        )
        with pytest.raises(DomainError) as denied:
            queries.mine(wrong, PersonalMonthlyQuery(**arguments))
        assert denied.value.status == 403
    finally:
        event.remove(engine, "before_cursor_execute", guard)
    assert seen


def test_model_month_uses_one_bounded_tool_and_saves_exact_evidence(models):
    m = models
    month = date(2024, 2, 1)
    days = [
        dict(
            day=(month + timedelta(days=i)).isoformat(),
            state="not_saved",
            coverage=None,
            snapshot_id=None,
            original=None,
            version=None,
            recorded_microseconds=None,
            retained_gap_microseconds=None,
            session_microseconds=None,
        )
        for i in range(29)
    ]
    raw = dict(
        node_id="node-a",
        mode="mine",
        month=month,
        timezone="America/Vancouver",
        read_at=m.clock[0],
        saved_days=0,
        days=days,
        recorded_microseconds=None,
        retained_gap_microseconds=None,
        session_microseconds=None,
        total_usage_microseconds=None,
    )
    value = MonthlyUsageSummary.model_construct(**raw)
    # Validate each missing day before computing the same stable content fingerprint.
    from aris.interfaces.usage.monthly_service import MonthlyUsageDay

    value = value.model_copy(
        update={"days": tuple(MonthlyUsageDay.model_validate(day) for day in days)}
    )
    value = MonthlyUsageSummary.model_validate(
        {**value.model_dump(), "fingerprint": value.content_fingerprint()}
    )
    value = PersonalMonthlySummary.from_saved(value)
    requests, reads = [], []

    def read(actor, query):
        assert actor.subject == m.member_actor.subject and query.month == month
        reads.append(query)
        return value

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert SAVED_MONTH_INSTRUCTIONS.strip() in body["messages"][0]["content"]
        if len(requests) == 1:
            assert {tool["function"]["name"] for tool in body["tools"]} == {TOOL.replace(".", "_")}
            return tool_call(TOOL.replace(".", "_"), {"node_id": "node-a", "month": "2024-02-01"})
        assert json.loads(body["messages"][-1]["content"])["facts"] == value.model_dump(mode="json")
        return httpx.Response(
            200, json=chat("No saved daily summaries for this month; the usage is unknown.")
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Read my saved February 2024 usage",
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

    asyncio.run(
        execute(
            m,
            run,
            respond,
            tools=(bind_read_tool(TOOL, PersonalMonthlyQuery, PersonalMonthlySummary, read),),
        )
    )
    assert len(requests) == 2 and len(reads) == 1
    assert all(allows_tool(purpose, TOOL) for purpose in ("resources", "lyra"))
    assert not any(allows_tool(purpose, TOOL) for purpose in ("chat", "vega", "nova"))
