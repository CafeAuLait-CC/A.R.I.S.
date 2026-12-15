"""Administrator daily facts are pinned saved totals, never another personal-query mode."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select

from aris.apps.composition.functional_reads import build_functional_reads, dispatch_functional_read
from aris.apps.ops.weekly_coverage import run_tick
from aris.core.access.models import ExternalIdentity, Permission, Role, RoleBinding, RolePermission
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.interfaces.usage.node_daily import NodeDailyQueries
from aris.interfaces.usage.personal_daily import PersonalDailyQuery
from aris.modules.lyra.saved_daily_summary import SavedDailySummaryReader
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.coverage_schedule_schemas import CoverageScheduleDefinition
from aris.modules.vega.models import AgentMessage
from tests.test_administration import NAMESPACE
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
from tests.test_weekly_coverage_schedule import setup

__all__ = [
    "admin_state",
    "corrections",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
]


def admin_access(sessions):
    with sessions.begin() as db:
        identities = tuple(
            row
            for row in db.scalars(select(ExternalIdentity))
            if row.namespace == NAMESPACE.namespace
        )
        admin = next(row for row in identities if row.external_id == "UADMIN")
        other = next(row for row in identities if row.user_id != admin.user_id)
        permission = db.scalar(select(Permission.id).where(Permission.name == "usage.read_all"))
        role, grant = str(uuid4()), str(uuid4())
        db.add(Role(id=role, name="node-day-admin-" + role))
        db.flush()
        db.add(RolePermission(role_id=role, permission_id=permission))
        db.add(
            RoleBinding(
                id=grant, user_id=admin.user_id, role_id=role, scope_type="node", scope_id="node-a"
            )
        )
        db.add(
            RoleBinding(
                id=str(uuid4()),
                user_id=other.user_id,
                role_id=role,
                scope_type="node",
                scope_id="node-a",
            )
        )
        actors = tuple(
            ExternalCommandActor(
                subject=ExternalSubject(
                    provider=row.provider, namespace=row.namespace, external_id=row.external_id
                ),
                request_id="node-day-fixture",
            )
            for row in (admin, other)
        )
        return *actors, grant


def test_node_day_before_week_uses_one_saved_summary_with_current_admin_scope(
    partition_recording, settings
):
    schedules, config, old, clock, graph = setup(partition_recording, settings)
    definition = CoverageScheduleDefinition.model_validate(
        {**old.model_dump(mode="json"), "daily_rollups": True}
    )
    config = config.model_copy(update={"plans": (definition,)})
    actor, member, grant = admin_access(schedules.sessions)
    # Node administrators do not need the optional personal projection enabled.
    reader = CoverageScheduleReader(schedules.sessions, (definition.id,), clock=schedules.clock)
    service = NodeDailyQueries(schedules.sessions, NAMESPACE, ("node-a",), reader)
    query = PersonalDailyQuery(node_id="node-a", day=definition.calendar.first_week)
    reads = []

    def report_read(conn, cursor, statement, *args):
        if any(
            name in statement.lower()
            for name in (
                "weekly_coverage_schedules",
                "weekly_daily_coverage_results",
                "usage_daily",
            )
        ):
            reads.append(statement)

    with schedules.sessions() as db:
        from aris.core.commands.schemas import ActorContext

        current_member = reader.access.resolve_external_in_transaction(db, member.subject)
        reader.require_report_in_transaction(
            db,
            ActorContext(actor_id=current_member.user_id, request_id="node-read-is-not-admin"),
            "node-a",
            "node",
        )
    engine = schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", report_read)
    try:
        with pytest.raises(DomainError) as denied:
            service.read(member, query)
    finally:
        event.remove(engine, "before_cursor_execute", report_read)
    assert denied.value.status == 403 and not reads
    assert service.read(actor, query).state == "not_saved"
    for _ in range(64):
        result = run_tick(config, schedules)
        assert not result["needs_attention"], result
        if result["plans"][0]["state"] == "day_saved":
            break
    else:
        pytest.fail("The first node day did not finish")
    with schedules.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    statements, check = no_detail_reads(schedules.sessions)
    engine = schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", check)
    try:
        current = service.read(actor, query)
        missing = service.read(
            actor, query.model_copy(update={"day": query.day + timedelta(days=1)})
        )
    finally:
        event.remove(engine, "before_cursor_execute", check)
    assert (
        statements
        and current.source == "calendar_day"
        and current.original is current.version is None
    )
    assert current.report.recorded_microseconds > 0 and current.report.users
    assert (
        sum(row.recorded_microseconds for row in current.report.users)
        == current.report.recorded_microseconds
    )
    assert all(row.retained_gap_microseconds is None for row in current.report.users)
    assert (
        current.report.total_usage_microseconds is None
        and current.report.session_microseconds is None
    )
    assert missing.state == "not_saved" and missing.report is None
    assert (
        "durations" not in current.model_dump_json() and "gpu_uuid" not in current.model_dump_json()
    )
    windows = UsageWindowReader(
        schedules.sessions, personal_node_projection=True, clock=schedules.clock
    )
    defaults = SavedDailySummaryReader(windows)
    with schedules.sessions() as db:
        principal = reader.access.resolve_external_in_transaction(db, actor.subject)
        from aris.core.commands.schemas import ActorContext

        context = ActorContext(actor_id=principal.user_id, request_id="default-saved-day")
        normal = defaults.read_in_transaction(
            db, context, current.report.snapshot_id, node_id="node-a", mode="node"
        )
        assert "owner_usage" not in normal.model_dump_json()
        with pytest.raises(DomainError) as mixed:
            defaults.read_many_in_transaction(
                db,
                context,
                (current.report.snapshot_id,),
                node_id="node-a",
                mode="mine",
                include_owner_usage=True,
            )
        assert mixed.value.status == 422
    runtime = build_functional_reads(node_daily_reports=service)
    assert dispatch_functional_read(
        runtime, actor, {"intent": "node_daily_report", **query.model_dump(mode="json")}
    ).facts == current.model_dump(mode="json")
    for extra in (
        {"owner_id": str(definition.calendar.owner_id)},
        {"mode": "mine"},
        {"timezone": "UTC"},
    ):
        with pytest.raises(DomainError) as invalid:
            dispatch_functional_read(
                runtime,
                actor,
                {"intent": "node_daily_report", **query.model_dump(mode="json"), **extra},
            )
        assert invalid.value.status == 422
    with schedules.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == grant))
    with pytest.raises(DomainError) as revoked:
        service.read(actor, query)
    assert revoked.value.status == 403


def test_node_day_follows_published_revision_and_rechecks_current_labels(corrections, monkeypatch):
    state = corrections
    actor, member, _ = admin_access(state.schedules.sessions)
    reader = CoverageScheduleReader(
        state.schedules.sessions, (state.definition.id,), clock=state.schedules.clock
    )
    service = NodeDailyQueries(state.schedules.sessions, NAMESPACE, ("node-a",), reader)
    query = PersonalDailyQuery(node_id="node-a", day=state.original.week)
    first = service.read(actor, query)
    assert (
        first.state == "saved"
        and first.source == "saved_weekly_report"
        and first.version.source == "original"
    )
    add_usage(state, query.day)
    work = ready(state, prepare(state, query.day).result["work_id"])
    assert service.read(actor, query).model_dump(exclude={"read_at"}) == first.model_dump(
        exclude={"read_at"}
    )
    published = publish(state, "use_revision", work=work)
    current = service.read(actor, query)
    assert current.version.reference == published.reference
    assert current.report.recorded_microseconds > first.report.recorded_microseconds
    assert current.report.snapshot_id != first.report.snapshot_id
    with monkeypatch.context() as patch:

        def missing(self, db, context, ids, **kwargs):
            assert ids == (current.report.snapshot_id,)
            return {}

        patch.setattr(SavedDailySummaryReader, "read_many_in_transaction", missing)
        result = service.read(actor, query)
        assert result.state == "not_saved" and result.report is None
        assert result.version == current.version and result.source == "saved_weekly_report"
    with state.schedules.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    seen, check = no_detail_reads(state.schedules.sessions)
    engine = state.schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", check)
    try:
        assert service.read(actor, query) == current
    finally:
        event.remove(engine, "before_cursor_execute", check)
    assert seen
    labeled = False
    labels = reader.access.labels_in_transaction
    require = reader.access.require_in_transaction

    def current_labels(*args, **kwargs):
        nonlocal labeled
        values = labels(*args, **kwargs)
        labeled = True
        return values

    def lost_access(*args, **kwargs):
        if labeled:
            raise DomainError("PERMISSION_DENIED", "Fixture scope changed after labels", 403)
        return require(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(reader.access, "labels_in_transaction", current_labels)
        patch.setattr(reader.access, "require_in_transaction", lost_access)
        with pytest.raises(DomainError) as lost:
            service.read(actor, query)
        assert lost.value.status == 403 and labeled
