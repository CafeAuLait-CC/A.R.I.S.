"""Node report summaries require current admin access, including all copied conversation text."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, event, select

from aris.apps.composition.functional_reads import build_functional_reads, dispatch_functional_read
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import bind_read_tool
from aris.intelligence.model_evidence import ModelRunDetails
from aris.intelligence.model_executor import (
    COMBINED_WEEK_INSTRUCTIONS,
    NODE_DAY_INSTRUCTIONS,
    NODE_WEEK_INSTRUCTIONS,
)
from aris.intelligence.model_records import ModelRunRow
from aris.intelligence.model_workspace_schemas import AskModel
from aris.intelligence.node_report_access import RESTRICTED_SOURCE_ANSWER, require_node_reports
from aris.interfaces.usage.combined_weekly import CombinedWeeklyQuery, CombinedWeeklySummary
from aris.interfaces.usage.node_daily import NodeDailySummary, SavedNodeDay
from aris.interfaces.usage.node_weekly import NodeWeeklyQueries, NodeWeeklySummary, SavedNodeWeek
from aris.interfaces.usage.personal_daily import PersonalDailyQuery
from aris.interfaces.usage.personal_weekly import PersonalWeeklyQuery
from aris.modules.nova.combined_coverage_week import CombinedCoverageWeek
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import schedule_canonical, schedule_fingerprint
from aris.modules.vega.models import AgentMessage
from tests.test_administration import NAMESPACE
from tests.test_model_read_plans import tool_call
from tests.test_model_saved_weeks import (
    admin_state,
    corrections,
    derivations,
    history_state,
    ledger,
    members,
    models,
    partition_recording,
)
from tests.test_model_workspace import chat, execute
from tests.test_report_corrections import add_usage, prepare, publish, ready

__all__ = [
    "admin_state",
    "corrections",
    "derivations",
    "history_state",
    "ledger",
    "members",
    "models",
    "partition_recording",
]
TOOL = "lyra.reports.weekly.node"


def test_node_report_requires_admin_and_read_all_and_reads_only_pinned_saved_totals(
    corrections, monkeypatch
):
    state = corrections
    sessions = state.schedules.sessions
    reader = CoverageScheduleReader(
        sessions,
        (state.definition.id,),
        clock=state.schedules.clock,
        include_node_for_personal=True,
    )
    with sessions.begin() as db:
        identities = {
            value.external_id: value
            for value in db.scalars(select(ExternalIdentity))
            if value.namespace == NAMESPACE.namespace
        }
        admin = identities["UADMIN"].user_id
        owner = str(state.definition.calendar.owner_id)
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
        role, grant = str(uuid4()), str(uuid4())
        db.add(Role(id=role, name="node-week-admin-" + role))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(
            RoleBinding(id=grant, user_id=admin, role_id=role, scope_type="node", scope_id="node-a")
        )
        subjects = {
            row.user_id: ExternalSubject(
                provider=row.provider, namespace=row.namespace, external_id=row.external_id
            )
            for row in identities.values()
        }
    actor = ExternalCommandActor(subject=subjects[admin], request_id="admin-node-week")
    nonadmin = ExternalCommandActor(subject=subjects[owner], request_id="node-reader-is-not-admin")
    query = PersonalWeeklyQuery(node_id="node-a", week=state.original.week)
    service = NodeWeeklyQueries(sessions, NAMESPACE, ("node-a",), reader)
    with sessions() as db:
        ordinary = reader.report_in_transaction(
            db, state.actor, state.original.id, node_id="node-a", mode="node"
        )
        assert "owner_usage" not in ordinary.model_dump_json()
        with pytest.raises(DomainError):
            reader.report_in_transaction(
                db,
                state.actor,
                state.original.id,
                node_id="node-a",
                mode="mine",
                include_owner_usage=True,
            )
    calls = []
    original_directory = reader.list_reports_in_transaction

    def directory(*args, **kwargs):
        calls.append(True)
        return original_directory(*args, **kwargs)

    monkeypatch.setattr(reader, "list_reports_in_transaction", directory)
    with pytest.raises(DomainError) as denied:
        service.read(nonadmin, query)
    assert denied.value.status == 403 and not calls
    add_usage(state, state.original.week)
    work = ready(state, prepare(state, state.original.week).result["work_id"])
    publication = publish(state, "use_revision", work=work)
    with sessions.begin() as db:
        db.execute(delete(AgentMessage))
    statements = []

    def saved_only(conn, cursor, sql, *args):
        statements.append(sql)
        assert sql.lstrip().split(maxsplit=1)[0].upper() in {"SELECT", "SET", "BEGIN"}
        assert not any(
            name in sql.lower()
            for name in ("agent_messages", "usage_ledger_entries", "usage_window_snapshots")
        )

    engine = sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", saved_only)
    try:
        result = service.read(actor, query)
        missing = service.read(
            actor, query.model_copy(update={"week": query.week - timedelta(days=7)})
        )
    finally:
        event.remove(engine, "before_cursor_execute", saved_only)
    assert statements and result.report.version.reference == publication.reference
    assert result.report.recorded_microseconds == publication.report.verified_usage_microseconds
    assert len(result.report.days) == 7 and result.report.users
    assert (
        sum(user.recorded_microseconds for user in result.report.users)
        == result.report.recorded_microseconds
    )
    assert all(
        user.retained_gap_microseconds is None and user.session_microseconds is None
        for user in result.report.users
    )
    assert str(result.report.users[0].owner_id) == owner
    assert missing.state == "not_saved" and missing.report is None
    runtime = build_functional_reads(node_weekly_reports=service)
    assert dispatch_functional_read(
        runtime, actor, {"intent": "node_weekly_report", **query.model_dump(mode="json")}
    ).facts == result.model_dump(mode="json")
    with pytest.raises(DomainError) as injected:
        dispatch_functional_read(
            runtime,
            actor,
            {"intent": "node_weekly_report", **query.model_dump(mode="json"), "owner_id": owner},
        )
    assert injected.value.status == 422
    original_labels = reader.access.labels_in_transaction
    original_require = reader.access.require_in_transaction
    labeled = False

    def labels(*args, **kwargs):
        nonlocal labeled
        values = original_labels(*args, **kwargs)
        labeled = True
        return values

    def require(*args, **kwargs):
        if labeled:
            raise DomainError("PERMISSION_DENIED", "Fixture admin access changed after labels", 403)
        return original_require(*args, **kwargs)

    with monkeypatch.context() as change:
        change.setattr(reader.access, "labels_in_transaction", labels)
        change.setattr(reader.access, "require_in_transaction", require)
        with pytest.raises(DomainError) as late:
            service.read(actor, query)
        assert late.value.status == 403 and labeled
    with sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == grant))
    with pytest.raises(DomainError) as lost_node:
        service.read(actor, query)
    assert lost_node.value.status == 403


@pytest.mark.parametrize("grain", ("week", "day", "combined"))
def test_admin_source_scope_survives_context_truncation_branches_recovery_and_revocation(
    models, monkeypatch, grain
):
    m, requests = models, []
    week = date(2026, 11, 2)
    report_id = uuid4()
    summary = NodeWeeklySummary(
        node_id="node-a",
        week=week,
        state="saved",
        read_at=m.clock[0],
        report=SavedNodeWeek(
            id=report_id,
            original={"id": report_id, "fingerprint": "a" * 64},
            version={"source": "original"},
            timezone="UTC",
            start_at=datetime(2026, 11, 2, tzinfo=UTC),
            end_at=datetime(2026, 11, 9, tzinfo=UTC),
            saved_at=datetime(2026, 11, 10, tzinfo=UTC),
            coverage="partial",
            recorded_microseconds=3600000000,
            total_usage_microseconds=None,
            retained_gap_microseconds=600000000,
            session_microseconds=4200000000,
            node_sampling_coverage=None,
            days=tuple(
                {
                    "day": week + timedelta(days=index),
                    "available": True,
                    "coverage": "partial",
                    "recorded_microseconds": 3600000000 if index == 0 else 0,
                    "retained_gap_microseconds": 600000000 if index == 0 else 0,
                    "session_microseconds": 4200000000 if index == 0 else 0,
                }
                for index in range(7)
            ),
            users=(
                {
                    "owner_id": m.member,
                    "display_name": "Private member name",
                    "recorded_microseconds": 3600000000,
                    "retained_gap_microseconds": 600000000,
                    "session_microseconds": 4200000000,
                },
            ),
        ),
    )
    tool = TOOL if grain == "week" else "lyra.reports.daily.node"
    query_type = PersonalWeeklyQuery if grain == "week" else PersonalDailyQuery
    summary_type = NodeWeeklySummary if grain == "week" else NodeDailySummary
    instructions = NODE_WEEK_INSTRUCTIONS if grain == "week" else NODE_DAY_INSTRUCTIONS
    if grain == "day":
        summary = NodeDailySummary(
            node_id="node-a",
            day=week,
            state="saved",
            timezone="UTC",
            source="calendar_day",
            original=None,
            version=None,
            read_at=m.clock[0],
            report=SavedNodeDay(
                snapshot_id=report_id,
                source_summary_fingerprint="a" * 64,
                snapshot_fingerprint="b" * 64,
                start_at="2026-11-02T00:00:00Z",
                end_at="2026-11-03T00:00:00Z",
                coverage="partial",
                recorded_microseconds=3600000000,
                total_usage_microseconds=None,
                retained_gap_microseconds=600000000,
                session_microseconds=4200000000,
                session_evidence_state="assessed",
                users=tuple(row.model_dump() for row in summary.report.users),
            ),
        )
    scopes = ("node-a", "node-b") if grain == "combined" else ("node-a",)
    scoped_role = None
    if grain == "combined":
        tool = "lyra.reports.weekly.combined.node"
        query_type, summary_type, instructions = (
            CombinedWeeklyQuery,
            CombinedWeeklySummary,
            COMBINED_WEEK_INSTRUCTIONS,
        )
        combined = CombinedCoverageWeek(
            week=week,
            timezone="UTC",
            start_at="2026-11-02T00:00:00Z",
            end_at="2026-11-09T00:00:00Z",
            nodes=(
                {
                    "node_id": "node-a",
                    "report_id": report_id,
                    "report_fingerprint": "a" * 64,
                    "coverage": "partial",
                    "verified_usage_microseconds": 3600000000,
                    "verified_retained_gap_microseconds": None,
                },
                {
                    "node_id": "node-b",
                    "report_id": None,
                    "report_fingerprint": None,
                    "coverage": "missing",
                    "verified_usage_microseconds": None,
                    "verified_retained_gap_microseconds": None,
                },
            ),
            coverage="partial",
            verified_usage_microseconds=3600000000,
            total_usage_microseconds=None,
            verified_retained_gap_microseconds=None,
            fingerprint="0" * 64,
        )
        combined = combined.model_copy(
            update={
                "fingerprint": schedule_fingerprint(
                    "combined_coverage_week", schedule_canonical(combined, exclude={"fingerprint"})
                )
            }
        )
        summary = CombinedWeeklySummary(
            node_ids=scopes,
            week=week,
            state="partially_saved",
            report=combined,
            gap_scope="not_assessed",
            session_microseconds=None,
            read_at=m.clock[0],
        )
        with m.service.sessions.begin() as db:
            original_role = db.scalar(select(Role.id).where(Role.name == "admin"))
            permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
            db.execute(
                delete(RolePermission).where(
                    RolePermission.role_id == original_role,
                    RolePermission.permission_id == permission,
                )
            )
            for node in scopes:
                role_id = str(uuid4())
                db.add(Role(id=role_id, name="explicit-node-" + role_id))
                db.flush()
                db.add(RolePermission(role_id=role_id, permission_id=permission))
                db.add(
                    RoleBinding(
                        id=str(uuid4()),
                        user_id=str(m.admin),
                        role_id=role_id,
                        scope_type="node",
                        scope_id=node,
                    )
                )
                if node == "node-b":
                    scoped_role = role_id
    private = "Private member name used one recorded GPU hour."
    mode = "node"

    def read(actor, query):
        with m.service.sessions() as db:
            require_node_reports(m.service.access, db, m.service.actor(db, actor), scopes)
        return summary

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if mode == "hello":
            assert private not in json.dumps(body) and "tools" not in body
            return httpx.Response(200, json=chat("Hello"))
        assert instructions.strip() in body["messages"][0]["content"]
        if mode == "node" and body["messages"][-1]["role"] == "user":
            return tool_call(
                tool.replace(".", "_"),
                {"node_ids": list(scopes), "week": week.isoformat()}
                if grain == "combined"
                else {"node_id": "node-a", grain: week.isoformat()},
            )
        if mode == "failed":
            return httpx.Response(503, json={"error": {"message": "Fixture unavailable"}})
        return httpx.Response(200, json=chat(private))

    async def run(runner):
        nonlocal mode
        first_request = AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Summarize the saved node week",
            purpose="lyra",
        )
        first, _ = m.service.submit(m.actor, first_request)
        runner.launch(m.actor, m.admin, first.id)
        await runner.wait(first.id)
        first = m.service.read_run(m.actor, first.id)
        assert first.answer == private and first.evidence[0].facts == summary.model_dump(
            mode="json"
        )
        with m.service.sessions() as db:
            admin_role = scoped_role or db.scalar(select(Role.id).where(Role.name == "admin"))
            all_permission = db.scalar(
                select(Permission.id).where(Permission.name == "usage.read_all")
            )
        midrun, _ = m.service.submit(
            m.actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="A node read revoked before the answer",
                purpose="lyra",
            ),
        )
        original_begin = m.service.begin_invocation

        def revoke_before_answer(actor, identifier, ordinal, request):
            if identifier == midrun.id and ordinal == 2:
                with m.service.sessions.begin() as db:
                    db.execute(
                        delete(RolePermission).where(
                            RolePermission.role_id == admin_role,
                            RolePermission.permission_id == all_permission,
                        )
                    )
            return original_begin(actor, identifier, ordinal, request)

        before_midrun = len(requests)
        with monkeypatch.context() as change:
            change.setattr(m.service, "begin_invocation", revoke_before_answer)
            runner.launch(m.actor, m.admin, midrun.id)
            await runner.wait(midrun.id)
        assert len(requests) == before_midrun + 1
        assert "Private member name" not in json.dumps(requests[-1])
        assert m.service.read_run(m.actor, midrun.id).source_access == "restricted"
        if grain == "combined":
            with m.service.sessions() as db:
                require_node_reports(m.service.access, db, m.admin, ("node-a",))
        with m.service.sessions.begin() as db:
            db.add(RolePermission(role_id=admin_role, permission_id=all_permission))
        mode = "follow"
        latest = first
        for _ in range(17):
            latest, _ = m.service.submit(
                m.actor,
                AskModel(
                    connection_id=m.connection.id,
                    client_request_id=uuid4(),
                    prompt="Keep the same summary",
                    conversation_id=first.conversation_id,
                    expected_version=latest.turn_index,
                ),
            )
            runner.launch(m.actor, m.admin, latest.id)
            await runner.wait(latest.id)
            latest = m.service.read_run(m.actor, latest.id)
        assert latest.context_omitted >= 1 and not latest.evidence
        with m.service.sessions() as db:
            row = db.get(ModelRunRow, str(latest.id))
            assert (
                ModelRunDetails.model_validate_json(row.result_details).node_report_scopes == scopes
            )
        branch, _ = m.service.submit(
            m.actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Use a branch",
                parent_conversation_id=first.conversation_id,
                parent_turn=latest.turn_index,
            ),
        )
        runner.launch(m.actor, m.admin, branch.id)
        await runner.wait(branch.id)
        mode = "failed"
        failed, _ = m.service.submit(
            m.actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="A failed branch",
                parent_conversation_id=branch.conversation_id,
                parent_turn=1,
            ),
        )
        runner.launch(m.actor, m.admin, failed.id)
        await runner.wait(failed.id)
        assert m.service.read_run(m.actor, failed.id).state == "failed"
        recovery = AskModel(
            connection_id=m.connection.id,
            client_request_id=uuid4(),
            prompt="Recover the failed branch",
            recover_run_id=failed.id,
            confirm_model_change=True,
            expected_connection_version=m.connection.version,
        )
        queued, _ = m.service.submit(m.actor, recovery)
        with m.service.sessions.begin() as db:
            role = scoped_role or db.scalar(select(Role.id).where(Role.name == "admin"))
            permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
            db.execute(
                delete(RolePermission).where(
                    RolePermission.role_id == role, RolePermission.permission_id == permission
                )
            )
        before = len(requests)
        assert m.service.workspace(m.actor).can_manage_shared
        assert m.service.workspace(m.actor).active_run.source_access == "restricted"
        runner.launch(m.actor, m.admin, queued.id)
        await runner.wait(queued.id)
        assert len(requests) == before, "Revoked queued context must stop before a provider call"
        for item in (first, latest, branch, failed, queued):
            view = m.service.read_run(m.actor, item.id)
            assert view.source_access == "restricted" and view.answer == RESTRICTED_SOURCE_ANSWER
            assert not view.evidence and private not in view.model_dump_json()
        conversation = m.service.read_conversation(m.actor, first.conversation_id)
        assert not conversation.can_continue and conversation.source_access == "restricted"
        assert private not in conversation.model_dump_json()
        replay, created = m.service.submit(m.actor, first_request)
        assert not created and replay.id == first.id and replay.source_access == "restricted"
        for parameters in (
            {"conversation_id": first.conversation_id, "expected_version": latest.turn_index},
            {"parent_conversation_id": first.conversation_id, "parent_turn": latest.turn_index},
            {
                "recover_run_id": failed.id,
                "confirm_model_change": True,
                "expected_connection_version": m.connection.version,
            },
        ):
            with pytest.raises(DomainError) as rejected:
                m.service.submit(
                    m.actor,
                    AskModel(
                        connection_id=m.connection.id,
                        client_request_id=uuid4(),
                        prompt="Do not copy restricted context",
                        **parameters,
                    ),
                )
            assert rejected.value.status == 403
        with m.service.sessions.begin() as db:
            db.add(RolePermission(role_id=role, permission_id=permission))
        assert m.service.read_run(m.actor, latest.id).answer == private
        with m.service.sessions.begin() as db:
            member_role = db.scalar(select(Role.id).where(Role.name == "member"))
            db.add(
                RoleBinding(
                    id=str(uuid4()),
                    user_id=str(m.admin),
                    role_id=member_role,
                    scope_type="global",
                    scope_id="*",
                )
            )
            manage = db.scalar(select(Permission.id).where(Permission.name == "identity.manage"))
            management_roles = select(RolePermission.role_id).where(
                RolePermission.permission_id == manage
            )
            db.execute(
                delete(RoleBinding).where(
                    RoleBinding.user_id == str(m.admin), RoleBinding.role_id.in_(management_roles)
                )
            )
        assert not m.service.workspace(m.actor).can_manage_shared
        assert m.service.read_run(m.actor, latest.id).source_access == "restricted"
        mode = "hello"
        ordinary, _ = m.service.submit(
            m.actor,
            AskModel(
                connection_id=m.connection.id,
                client_request_id=uuid4(),
                prompt="Only Hello",
                purpose="chat",
            ),
        )
        runner.launch(m.actor, m.admin, ordinary.id)
        await runner.wait(ordinary.id)
        assert m.service.read_run(m.actor, ordinary.id).answer == "Hello"
        with m.service.sessions() as db:
            assert db.get(ModelRunRow, str(first.id)).answer == private
        assert m.service.conversation_usage(m.actor, first.conversation_id).totals.attempts == 19

    asyncio.run(
        execute(
            m,
            run,
            respond,
            tools=(bind_read_tool(tool, query_type, summary_type, read),),
        )
    )
