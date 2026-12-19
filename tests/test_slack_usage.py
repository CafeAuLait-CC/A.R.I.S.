from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text, update

from aris.apps.api.main import create_app
from aris.apps.composition import functional_reads
from aris.apps.composition.functional_reads import (
    BriefUnavailable,
    MineUsageInput,
    build_functional_reads,
    dispatch_functional_read,
    read_workspace_brief,
)
from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.models import ExternalIdentity, Permission, RoleBinding, RolePermission, User
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.models import CommandIntakeReceipt, CommandJob
from aris.core.contracts import DomainError
from aris.intelligence.functional import ReadToolCall
from aris.interfaces.members.general_hardware import GeneralHardwareQueries
from aris.interfaces.slack.models import SlackHomeJob, SlackReceipt
from aris.interfaces.slack.usage import SlackUsageQueries, recorded_duration
from aris.interfaces.usage.personal import PersonalUsageQueries
from aris.modules.lyra.models import UsageLedgerEntryRow
from aris.modules.vega.models import Node
from aris.modules.vega.service import VegaService
from tests.test_administration import admin_state
from tests.test_m2_composition import config
from tests.test_mapping_history import history_state
from tests.test_recorded_usage import readings
from tests.test_slack import signed, slack_settings, slash
from tests.test_usage_derivations import derivations
from tests.test_usage_ledger import counts, ledger

__all__ = ["admin_state", "history_state", "derivations", "ledger", "readings", "slack_settings"]
NAMESPACE = IdentityNamespace(provider="slack", namespace="TFIXTURE")
CONTEXT = ExternalCommandActor(
    subject={"provider": "slack", "namespace": "TFIXTURE", "external_id": "UFIRST"},
    request_id="fixture-slack-usage",
)


@pytest.fixture
def usage_slack(readings, settings, slack_settings, monkeypatch):
    state, (original, actor, other, ids), _ = readings
    queries = PersonalUsageQueries(
        original.sessions, NAMESPACE, ("node-a", "node-b"), clock=original.clock
    )
    # Relative Slack periods follow these fixture observations. Keep the underlying
    # ledger read clock at its actual posting cutoff, so snapshot checks remain real.
    period_at = state[3].recording_start_at + timedelta(minutes=5)
    queries.clock = lambda: period_at
    adapter = SlackUsageQueries(queries)
    slack = slack_settings.model_copy(update={"team_id": "TFIXTURE"})

    def no_external_send(*args, **kwargs):
        raise AssertionError("usage query attempted outbound HTTP")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_external_send)
    with TestClient(create_app(settings, slack, slack_usage=adapter)) as client:
        yield client, queries, readings, slack


def request(client, operation="usage node-a week", **changes):
    return slash(client, operation, team_id="TFIXTURE", user_id="UFIRST", **changes)


def queue_counts(queries):
    with queries.sessions() as session:
        return tuple(
            session.scalar(select(func.count()).select_from(model))
            for model in (CommandIntakeReceipt, CommandJob, SlackReceipt, SlackHomeJob)
        )


def test_signed_usage_is_current_subject_only_ephemeral_and_never_writes_or_sends(
    usage_slack, monkeypatch
):
    client, queries, readings, _ = usage_slack
    state, (_, actor, other, _), _ = readings
    before, queues = counts(state), queue_counts(queries)
    help = request(client, "usage")
    assert help.status_code == 200 and "node-a" in help.text and "node-b" not in help.text
    seen = []
    original = queries.usage.summary_in_transaction

    def observe(session, context, query):
        seen.append(context.actor_id)
        return original(session, context, query)

    monkeypatch.setattr(queries.usage, "summary_in_transaction", observe)
    response = request(client, owner_id=str(other), actor_id=str(other), node_id="node-b")
    assert response.status_code == 200 and response.json()["response_type"] == "ephemeral"
    assert seen == [actor.actor_id] and "30 GPU seconds recorded" in response.text
    assert (
        "Source coverage is unknown" in response.text
        and "remaining quota are unavailable" in response.text
    )
    assert str(other) not in response.text and "no-store" in response.headers["cache-control"]
    assert counts(state) == before and queue_counts(queries) == queues
    invalid = request(client, "usage node-a month")
    assert "Use /gpu usage" in invalid.text and len(seen) == 1


def test_usage_empty_is_distinct_from_unknown_user_revocation_or_unauthorized_node(usage_slack):
    client, queries, readings, _ = usage_slack
    _, (_, actor, _, ids), _ = readings
    assert "not authorized" in request(client, "usage node-b").text
    with queries.sessions.begin() as session:
        session.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(actor.actor_id),
                role_id=ids["role"],
                scope_type="node",
                scope_id="node-b",
            )
        )
    empty = request(client, "usage node-b today")
    assert (
        "No entries have been recorded" in empty.text
        and "Actual usage remains unknown" in empty.text
    )
    with queries.sessions.begin() as session:
        session.execute(delete(RoleBinding).where(RoleBinding.user_id == str(actor.actor_id)))
    denied = request(client)
    assert "not authorized" in denied.text and "0 GPU seconds" not in denied.text
    with queries.sessions.begin() as session:
        session.execute(delete(ExternalIdentity).where(ExternalIdentity.external_id == "UFIRST"))
    assert "not authorized" in request(client, "usage").text


def test_functional_usage_is_bound_to_the_authenticated_role_and_subject(usage_slack):
    _, queries, readings, _ = usage_slack
    state, (_, user, other, _), _ = readings
    initial, queues = counts(state), queue_counts(queries)
    runtime = build_functional_reads(usage=queries)
    manifest = runtime.manifest("lyra")
    assert manifest.display_name == "Lyra"
    (tool,) = manifest.tools
    assert tool.name == "lyra.usage.mine" and tool.effect == "read" and tool.schema_version == 1
    assert tool.input_schema["additionalProperties"] is False
    assert not runtime.manifest("aris_orchestrator").tools
    assert not runtime.manifest("vega").tools
    call = ReadToolCall(name=tool.name, arguments={"node_id": "node-a"})
    for role in ("nova", "vega", "aris_orchestrator"):
        with pytest.raises(DomainError) as denied:
            runtime.open_session(role, CONTEXT).invoke(call)
        assert denied.value.code == "TOOL_NOT_ALLOWED"
    session = runtime.open_session("lyra", CONTEXT, max_calls=1)
    read = session.invoke(call)
    assert read.facts == queries.mine(CONTEXT, "node-a", "week").model_dump(mode="json")
    assert read.request_id == CONTEXT.request_id and str(other) not in read.model_dump_json()
    with pytest.raises(DomainError) as spent:
        session.invoke(call)
    assert spent.value.code == "TOOL_BUDGET_EXHAUSTED"
    separate = runtime.open_session("lyra", CONTEXT)
    with pytest.raises(DomainError) as changed_subject:
        separate.invoke(
            ReadToolCall(name=tool.name, arguments={"node_id": "node-a", "owner_id": str(other)})
        )
    assert changed_subject.value.code == "TOOL_INPUT_INVALID"
    with pytest.raises(DomainError) as wrong_version:
        separate.invoke(ReadToolCall(name=tool.name, schema_version=2, arguments=call.arguments))
    assert wrong_version.value.code == "TOOL_SCHEMA_UNSUPPORTED"
    assert counts(state) == initial and queue_counts(queries) == queues
    with queries.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.user_id == str(user.actor_id)))
    with pytest.raises(DomainError) as revoked:
        separate.invoke(call)
    assert revoked.value.code == "PERMISSION_DENIED"


def test_vega_read_tool_reuses_member_hardware_scope_and_preserves_unknown(usage_slack, settings):
    _, queries, readings, _ = usage_slack
    _, (_, _, _, ids), _ = readings
    vega = VegaService(queries.sessions, settings)
    hardware = GeneralHardwareQueries(vega, queries.namespace, ("node-a", "node-b"))
    runtime = build_functional_reads(usage=queries, hardware=hardware)
    session = runtime.open_session("vega", CONTEXT)
    arguments = {"node_id": "node-a"}
    call = ReadToolCall(name="vega.hardware.general", arguments=arguments)
    with pytest.raises(DomainError) as ungranted:
        session.invoke(call)
    assert ungranted.value.code == "PERMISSION_DENIED"
    grant = str(uuid4())
    with queries.sessions.begin() as db:
        db.add(Permission(id=grant, name="usage.read_general"))
        db.flush()
        db.add(RolePermission(role_id=ids["role"], permission_id=grant))
        db.execute(
            update(Node)
            .where(Node.id == "node-a")
            .values(
                observed_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
        )
    result = session.invoke(call)
    assert result.facts == hardware.read(CONTEXT, "node-a").model_dump(mode="json")
    assert result.facts["status"] == "OFFLINE" and result.facts["cpu_percent"] is None
    assert result.facts["gpus"][0]["state"] == "unknown"
    assert result.facts["gpus"][0]["utilization_percent"] is None
    for excluded in ("hostname", "gpu_uuid", "linux-user", "reported_processes"):
        assert excluded not in result.model_dump_json()
    with pytest.raises(DomainError) as other_node:
        session.invoke(ReadToolCall(name=call.name, arguments={"node_id": "node-b"}))
    assert other_node.value.code == "PERMISSION_DENIED"


def test_workspace_brief_preserves_per_tool_authority_and_discards_late_results(
    usage_slack, settings, monkeypatch
):
    _, queries, readings, _ = usage_slack
    state, (_, _, other, _), _ = readings
    before, queues = counts(state), queue_counts(queries)
    vega = VegaService(queries.sessions, settings)
    hardware = GeneralHardwareQueries(vega, queries.namespace, ("node-a", "node-b"))
    runtime = build_functional_reads(usage=queries, hardware=hardware)
    query = MineUsageInput(node_id="node-a")
    brief = read_workspace_brief(runtime, CONTEXT, query)
    no_hardware, usage, no_reservations = brief.sections
    assert no_hardware == BriefUnavailable(tool="vega.hardware.general", reason="access_denied")
    assert usage.facts == queries.mine(CONTEXT, "node-a", "week").model_dump(mode="json")
    assert usage.request_id == brief.request_id == CONTEXT.request_id
    assert no_reservations == BriefUnavailable(tool="nova.reservations.mine", reason="not_enabled")
    assert str(other) not in brief.model_dump_json()

    time_now = [1.0]
    original = queries.mine

    def late(*args):
        result = original(*args)
        time_now[0] += 9
        return result

    monkeypatch.setattr(functional_reads, "monotonic", lambda: time_now[0])
    monkeypatch.setattr(queries, "mine", late)
    late_brief = read_workspace_brief(runtime, CONTEXT, query)
    assert late_brief.sections == (
        no_hardware,
        BriefUnavailable(tool="lyra.usage.mine", reason="deadline"),
        BriefUnavailable(tool="nova.reservations.mine", reason="deadline"),
    )
    assert counts(state) == before and queue_counts(queries) == queues


def test_functional_intent_dispatch_keeps_subject_and_tool_selection_server_side(usage_slack):
    _, queries, _, _ = usage_slack
    runtime = build_functional_reads(usage=queries)
    with pytest.raises(ValueError, match="original personal query"):
        build_functional_reads(reservation_changes=True)
    with pytest.raises(DomainError) as disabled:
        dispatch_functional_read(
            runtime,
            CONTEXT,
            {
                "intent": "reservation_change_preview",
                "reservation_id": str(uuid4()),
                "operation": "cancel",
            },
        )
    assert disabled.value.code == "TOOL_NOT_ALLOWED"
    request = {"intent": "personal_usage", "node_id": "node-a", "period": "today"}
    result = dispatch_functional_read(runtime, CONTEXT, request)
    assert result.tool == "lyra.usage.mine"
    assert result.facts == queries.mine(CONTEXT, "node-a", "today").model_dump(mode="json")
    for invalid in (
        {**request, "actor_id": "other-member"},
        {**request, "tool": "nova.reservations.mine"},
        {**request, "intent": "modify_user"},
        {**request, "intent": "hardware"},
    ):
        with pytest.raises(DomainError) as rejected:
            dispatch_functional_read(runtime, CONTEXT, invalid)
        assert rejected.value.code == "FUNCTIONAL_INPUT_INVALID"
    with pytest.raises(DomainError) as denied:
        dispatch_functional_read(runtime, CONTEXT, {**request, "node_id": "node-b"})
    assert denied.value.code == "PERMISSION_DENIED"


def test_usage_signature_and_workspace_validation_precede_query_and_default_is_disabled(
    usage_slack, settings, slack_settings, monkeypatch
):
    client, queries, _, _ = usage_slack

    def forbidden(*args, **kwargs):
        raise AssertionError("untrusted Slack body reached usage adapter")

    monkeypatch.setattr(queries, "mine", forbidden)
    cases = []
    for changes, status in (({"team_id": "OTHER"}, 403), ({"user_id": "bad user"}, 422)):
        body = urlencode(
            {
                "team_id": "TFIXTURE",
                "user_id": "UFIRST",
                "command": "/gpu",
                "text": "usage node-a",
                **changes,
            }
        ).encode()
        cases.append((body, signed(body, "application/x-www-form-urlencoded"), status))
    body = urlencode(
        {"team_id": "TFIXTURE", "user_id": "UFIRST", "command": "/gpu", "text": "usage node-a"}
    ).encode()
    bad = signed(body, "application/x-www-form-urlencoded")
    bad["X-Slack-Signature"] = "v0=" + "0" * 64
    cases.append((body, bad, 401))
    duplicate = body + b"&user_id=USECOND"
    cases.append((duplicate, signed(duplicate, "application/x-www-form-urlencoded"), 422))
    for body, headers, status in cases:
        assert client.post("/slack/commands", content=body, headers=headers).status_code == status
    with TestClient(create_app(settings, slack_settings)) as default:
        response = slash(default, "usage node-a")
        assert response.status_code == 503 and "not enabled" in response.text


def test_usage_reporting_window_uses_user_timezone_and_rechecks_identity(usage_slack, monkeypatch):
    _, queries, readings, _ = usage_slack
    _, (_, actor, _, ids), _ = readings
    with queries.sessions.begin() as session:
        session.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=str(actor.actor_id),
                role_id=ids["role"],
                scope_type="node",
                scope_id="node-b",
            )
        )
        session.execute(
            update(User).where(User.id == str(actor.actor_id)).values(timezone="America/New_York")
        )
    clock = {"now": datetime(2026, 3, 8, 17, tzinfo=UTC)}
    native = PersonalUsageQueries(
        queries.sessions, NAMESPACE, ("node-b",), clock=lambda: clock["now"]
    )
    result = native.mine(CONTEXT, "node-b", "today")
    assert (
        result.start_at == datetime(2026, 3, 8, 5, tzinfo=UTC)
        and (result.end_at - result.start_at).total_seconds() == 12 * 3600
    )
    assert result.total_usage_microseconds is None and not result.quota_usage_available
    clock["now"] = datetime(2026, 3, 9, 4, tzinfo=UTC)
    with pytest.raises(DomainError) as error:
        native.mine(CONTEXT, "node-b", "week")
    assert error.value.code == "WINDOW_NOT_STARTED"
    resolve = native.access.resolve_external_in_transaction
    calls = 0

    def revoke(session, subject):
        nonlocal calls
        calls += 1
        return resolve(session, subject) if calls == 1 else None

    monkeypatch.setattr(native.access, "resolve_external_in_transaction", revoke)
    with pytest.raises(DomainError) as error:
        native.choices(CONTEXT)
    assert error.value.code == "PERMISSION_DENIED"
    assert recorded_duration(1) == "0.000001 GPU seconds"


def test_usage_composes_without_http_tokens_or_reservation_callbacks(usage_slack, settings):
    _, _, _, slack = usage_slack
    cfg = config(
        namespace=NAMESPACE,
        commands=("reservation.cancel",),
        rules=None,
        maintenance=(),
        slack_callbacks=False,
        user_tokens=(),
        slack_usage_nodes=("node-a",),
        reservation_home=True,
    )
    with TestClient(create_app(settings, slack, m2_config=cfg)) as client:
        assert client.app.state.m2.user_api is None and client.app.state.m2.slack_usage is not None
        assert client.app.state.m2.home.usage_available
        assert "node-a" in request(client, "usage").text
        assert client.get("/internal/usage/ui").status_code == 404


def test_postgresql_personal_usage_is_read_only_and_recovers_after_ledger_lock(
    usage_slack, monkeypatch
):
    client, queries, readings, _ = usage_slack
    engine = queries.sessions.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL read-only and real lock wait")
    before = counts(readings[0])
    original = queries.usage.summary_in_transaction

    def checked(session, actor, query):
        assert session.scalar(text("SHOW transaction_read_only")) == "on"
        return original(session, actor, query)

    monkeypatch.setattr(queries.usage, "summary_in_transaction", checked)
    assert "30 GPU seconds recorded" in request(client).text
    with queries.sessions() as blocker:
        blocker.execute(
            text("LOCK TABLE " + UsageLedgerEntryRow.__tablename__ + " IN ACCESS EXCLUSIVE MODE")
        )
        failed = request(client)
        assert "temporarily unavailable" in failed.text and "0 GPU seconds" not in failed.text
        blocker.rollback()
    assert "30 GPU seconds recorded" in request(client).text and counts(readings[0]) == before


def test_member_week_read_has_a_separate_bounded_budget(usage_slack, monkeypatch):
    _, slack, _, _ = usage_slack
    portal = PersonalUsageQueries(
        slack.sessions, NAMESPACE, ("node-a",), clock=slack.usage.clock, portal=True
    )
    assert slack.usage.timeout_ms == 1200
    assert portal.usage.timeout_ms == 4200
    for service, seconds, late in [(slack, 1.8, True), (portal, 1.8, False), (portal, 4.6, True)]:
        ticks = iter([0.0, seconds])
        monkeypatch.setattr("aris.interfaces.usage.personal.monotonic", ticks.__next__)
        if late:
            with pytest.raises(DomainError) as error:
                service.choices(CONTEXT)
            assert error.value.code == "RETRYABLE_DATABASE_ERROR"
        else:
            assert service.choices(CONTEXT) == ("node-a",)
