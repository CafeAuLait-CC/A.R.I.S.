"""Daily model facts use retained own summaries before and after weekly publication."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, event, select

from aris.apps.composition.functional_reads import build_functional_reads, dispatch_functional_read
from aris.apps.ops.weekly_coverage import run_tick
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.conversation_purpose import allows_tool
from aris.intelligence.functional import ReadToolCall, bind_read_tool
from aris.intelligence.model_executor import SAVED_DAY_INSTRUCTIONS
from aris.intelligence.model_workspace_schemas import AskModel
from aris.interfaces.usage.personal_daily import (
    PersonalDailyQueries,
    PersonalDailyQuery,
    PersonalDailySummary,
)
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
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
from tests.test_weekly_coverage_schedule import setup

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
TOOL = "lyra.reports.daily.mine"


def own_subjects(sessions):
    with sessions.begin() as db:
        identities = tuple(
            row
            for row in db.scalars(select(ExternalIdentity))
            if row.namespace == NAMESPACE.namespace
        )
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_own"))
        assert permission is not None
        role = str(uuid4())
        db.add(Role(id=role, name="saved-day-fixture-" + role))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        result = {}
        for row in identities:
            db.add(
                RoleBinding(
                    id=str(uuid4()),
                    user_id=row.user_id,
                    role_id=role,
                    scope_type="node",
                    scope_id="node-a",
                )
            )
            result[row.user_id] = ExternalCommandActor(
                subject=ExternalSubject(
                    provider=row.provider, namespace=row.namespace, external_id=row.external_id
                ),
                request_id="saved-day-fixture",
            )
        return result


def no_detail_reads(sessions):
    statements = []

    def check(conn, cursor, sql, *args):
        statements.append(sql)
        assert not any(
            name in sql.lower()
            for name in ("agent_messages", "usage_ledger_entries", "usage_window_snapshots")
        ), sql
        assert sql.lstrip().split(maxsplit=1)[0].upper() in {"SELECT", "BEGIN", "SET"}

    return statements, check


def test_personal_saved_day_before_weekly_report_without_raw_or_interval_reads(
    partition_recording, settings
):
    schedules, config, old, clock, graph = setup(partition_recording, settings)
    definition = CoverageScheduleDefinition.model_validate(
        {**old.model_dump(mode="json"), "daily_rollups": True}
    )
    config = config.model_copy(update={"plans": (definition,)})
    subjects = own_subjects(schedules.sessions)
    actor = subjects[str(definition.calendar.owner_id)]
    other = next(
        value for key, value in subjects.items() if key != str(definition.calendar.owner_id)
    )
    reader = CoverageScheduleReader(
        schedules.sessions, (definition.id,), clock=schedules.clock, include_node_for_personal=True
    )
    queries = PersonalDailyQueries(schedules.sessions, NAMESPACE, ("node-a",), reader)
    query = PersonalDailyQuery(node_id="node-a", day=definition.calendar.first_week)
    assert queries.mine(actor, query).state == "not_saved"
    for _ in range(64):
        result = run_tick(config, schedules)
        assert not result["needs_attention"], result
        if result["plans"][0]["state"] == "day_saved":
            break
    else:
        pytest.fail("First daily summary did not finish")
    with schedules.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    seen, check = no_detail_reads(schedules.sessions)
    engine = schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", check)
    try:
        own = queries.mine(actor, query)
        empty = queries.mine(other, query)
        pending = queries.mine(
            actor, query.model_copy(update={"day": query.day + timedelta(days=1)})
        )
        future = queries.mine(
            actor, query.model_copy(update={"day": query.day + timedelta(days=14)})
        )
    finally:
        event.remove(engine, "before_cursor_execute", check)
    assert seen and own.state == "saved" and own.source == "calendar_day"
    assert own.report.recorded_microseconds > 0 and own.original is own.version is None
    assert own.report.session_microseconds is None and own.report.total_usage_microseconds is None
    assert empty.state == "saved" and empty.report.recorded_microseconds == 0
    assert empty.report.total_usage_microseconds is None
    assert pending.state == future.state == "not_saved" and pending.report is future.report is None
    assert "owner_id" not in own.model_dump_json() and "durations" not in own.model_dump_json()
    runtime = build_functional_reads(daily_reports=queries)
    host = build_builtin_host(runtime)
    description = next(
        item
        for item in host.catalog().workflows
        if item.manifest.plugin_id == "plugin.aris.personal_saved_day"
    )
    workflow = RunReadWorkflow(
        plugin_id=description.manifest.plugin_id,
        version=description.manifest.version,
        fingerprint=description.fingerprint,
        parameters={"node_id": "node-a", "day": query.day.isoformat()},
    )
    event.listen(engine, "before_cursor_execute", check)
    try:
        captured = host.execute(other, workflow)
    finally:
        event.remove(engine, "before_cursor_execute", check)
    assert captured.attempted_calls == 1 and captured.state == "completed"
    assert captured.tasks[0].fact.facts == empty.model_dump(mode="json")
    assert dispatch_functional_read(
        runtime, other, {"intent": "personal_daily_report", **query.model_dump(mode="json")}
    ).facts == empty.model_dump(mode="json")
    for extra in (
        {"owner_id": str(definition.calendar.owner_id)},
        {"mode": "node"},
        {"timezone": "UTC"},
        {"id": str(uuid4())},
    ):
        with pytest.raises(DomainError) as injected:
            dispatch_functional_read(
                runtime,
                other,
                {"intent": "personal_daily_report", **query.model_dump(mode="json"), **extra},
            )
        assert injected.value.status == 422
    for role in ("vega", "nova", "aris_orchestrator"):
        with pytest.raises(DomainError):
            runtime.open_session(role, other).invoke(
                ReadToolCall(name=TOOL, arguments=query.model_dump(mode="json"))
            )
    with pytest.raises(DomainError) as node:
        queries.mine(actor, query.model_copy(update={"node_id": "node-b"}))
    assert node.value.status == 403
    with schedules.sessions.begin() as db:
        db.execute(
            delete(RoleBinding).where(
                RoleBinding.user_id
                == str(next(key for key, value in subjects.items() if value == other))
            )
        )
    with pytest.raises(DomainError) as revoked:
        queries.mine(other, query)
    assert revoked.value.status == 403
    denied = host.execute(other, workflow)
    assert denied.tasks[0].state == "access_denied" and denied.tasks[0].fact is None


def test_personal_day_pins_published_revision_and_rechecks_after_read(corrections, monkeypatch):
    state = corrections
    subjects = own_subjects(state.schedules.sessions)
    actor = subjects[str(state.definition.calendar.owner_id)]
    reader = CoverageScheduleReader(
        state.schedules.sessions,
        (state.definition.id,),
        clock=state.schedules.clock,
        include_node_for_personal=True,
    )
    queries = PersonalDailyQueries(state.schedules.sessions, NAMESPACE, ("node-a",), reader)
    query = PersonalDailyQuery(node_id="node-a", day=state.original.week)
    first = queries.mine(actor, query)
    assert first.state == "saved" and first.source == "saved_weekly_report"
    assert first.version.source == "original"
    add_usage(state, query.day)
    pending = prepare(state, query.day)
    work = ready(state, pending.result["work_id"])
    assert queries.mine(actor, query).model_dump(exclude={"read_at"}) == first.model_dump(
        exclude={"read_at"}
    ), "Prepared revisions are not published daily facts"
    published = publish(state, "use_revision", work=work)
    current = queries.mine(actor, query)
    assert current.version.reference == published.reference
    assert current.report.recorded_microseconds > first.report.recorded_microseconds
    assert current.report.snapshot_id != first.report.snapshot_id
    with state.schedules.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    seen, check = no_detail_reads(state.schedules.sessions)
    engine = state.schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", check)
    try:
        assert queries.mine(actor, query) == current
    finally:
        event.remove(engine, "before_cursor_execute", check)
    assert seen and first.version.source == "original"
    from aris.modules.lyra.saved_daily_summary import SavedDailySummaryReader

    original = SavedDailySummaryReader.read_many_in_transaction
    original_require = reader.access.require_in_transaction
    with monkeypatch.context() as missing_patch:

        def missing(self, db, context, ids, **kwargs):
            assert ids == (current.report.snapshot_id,), "Do not fall back to a revised old day"
            return {}

        missing_patch.setattr(SavedDailySummaryReader, "read_many_in_transaction", missing)
        missing = queries.mine(actor, query)
        assert missing.state == "not_saved" and missing.report is None
        assert missing.version == current.version and missing.source == "saved_weekly_report"
    finished = False

    def read(*args, **kwargs):
        nonlocal finished
        result = original(*args, **kwargs)
        finished = True
        return result

    def require(*args, **kwargs):
        if finished:
            raise DomainError("PERMISSION_DENIED", "Fixture changed after daily read", 403)
        return original_require(*args, **kwargs)

    monkeypatch.setattr(SavedDailySummaryReader, "read_many_in_transaction", read)
    monkeypatch.setattr(reader.access, "require_in_transaction", require)
    with pytest.raises(DomainError) as late:
        queries.mine(actor, query)
    assert late.value.status == 403


def test_model_saved_day_keeps_exact_source_and_distinguishes_missing(models):
    m, requests, reads = models, [], []
    from datetime import date

    from pydantic import ValidationError

    from aris.interfaces.usage.personal_daily import PersonalSavedDailyTotals

    long_day = value_data = dict(
        node_id="node-a",
        day=date(2026, 11, 1),
        state="saved",
        timezone="America/New_York",
        source="calendar_day",
        original=None,
        version=None,
        read_at="2026-11-10T00:00:00Z",
        report=PersonalSavedDailyTotals(
            snapshot_id=uuid4(),
            source_summary_fingerprint="a" * 64,
            snapshot_fingerprint="b" * 64,
            start_at="2026-11-01T04:00:00Z",
            end_at="2026-11-02T05:00:00Z",
            coverage="complete",
            recorded_microseconds=0,
            total_usage_microseconds=0,
            retained_gap_microseconds=None,
            session_microseconds=None,
            session_evidence_state="not_assessed",
        ),
    )
    long_day = PersonalDailySummary.model_validate(long_day)
    assert (long_day.report.end_at - long_day.report.start_at).total_seconds() == 25 * 3600
    with pytest.raises(ValidationError):
        PersonalDailySummary.model_validate({**value_data, "timezone": "UTC"})

    value = PersonalDailySummary(
        node_id="node-a",
        day=date(2026, 11, 9),
        state="not_saved",
        timezone="UTC",
        source="not_saved",
        original=None,
        version=None,
        report=None,
        read_at=m.clock[0],
    )

    def read(actor, query):
        assert actor.subject == m.member_actor.subject and query.day == value.day
        reads.append(query)
        return value

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert SAVED_DAY_INSTRUCTIONS.strip() in body["messages"][0]["content"]
        if len(requests) == 1:
            assert {row["function"]["name"] for row in body["tools"]} == {TOOL.replace(".", "_")}
            return tool_call(TOOL.replace(".", "_"), {"node_id": "node-a", "day": "2026-11-09"})
        assert json.loads(body["messages"][-1]["content"])["facts"] == value.model_dump(mode="json")
        return httpx.Response(
            200, json=chat("No saved daily summary; this does not mean zero use.")
        )

    async def run(runner):
        view, _ = m.service.submit(
            m.member_actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Read my saved day",
                purpose="lyra",
            ),
        )
        runner.launch(m.member_actor, m.member, view.id)
        await runner.wait(view.id)
        result = m.service.read_run(m.member_actor, view.id)
        assert result.state == "completed" and len(result.evidence) == 1
        assert result.evidence[0].facts == value.model_dump(mode="json")
        assert (
            m.service.conversation_usage(m.member_actor, view.conversation_id).totals.attempts == 2
        )

    asyncio.run(
        execute(
            m,
            run,
            respond,
            tools=(bind_read_tool(TOOL, PersonalDailyQuery, PersonalDailySummary, read),),
        )
    )
    assert len(requests) == 2 and len(reads) == 1
    assert all(allows_tool(purpose, TOOL) for purpose in ("resources", "lyra"))
    assert not any(allows_tool(purpose, TOOL) for purpose in ("chat", "vega", "nova"))
