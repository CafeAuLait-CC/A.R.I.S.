from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4, uuid5

import pytest

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.daily_aggregate_schemas import aggregate_daily_rollup
from aris.modules.lyra.shared_day_revision import revise_shared_day
from aris.modules.lyra.weekly_from_daily import WeeklyFromDailyQuery, weekly_from_daily
from aris.modules.nova.coverage_schedule_schemas import DailyCoveragePeriodResult
from aris.modules.nova.report_correction_schemas import (
    ReportCorrectionChoice,
    ReportVersionReference,
    SelectedReportDay,
    StoredReportPublication,
)
from aris.modules.nova.report_selection import SelectedCoverageReport
from aris.modules.nova.shared_week_projection import (
    compose_shared_week,
    shared_week_usage_in_transaction,
)
from tests import test_shared_day_revision as daily


@pytest.fixture
def week(monkeypatch):
    monday = daily.START - timedelta(days=daily.START.weekday())
    query = WeeklyFromDailyQuery(node_id="node-a", week=monday.date(), timezone="UTC")
    originals, selected, revisions = [], [], []
    for index in range(7):
        start = monday + timedelta(days=index)
        monkeypatch.setattr(daily, "START", start)
        monkeypatch.setattr(daily, "END", start + timedelta(days=1))
        old = daily.snapshot()
        original = daily.selection(old)
        base = daily.selection(daily.snapshot(revised=True)) if index == 4 else original
        originals.append(original["rollup"])
        selected.append(base["rollup"])
        if index in (2, 4):
            revisions.append(
                revise_shared_day(
                    original=old,
                    **base,
                    evidence=(daily.proof(old, "GPU-A"), daily.proof(old, "GPU-B")),
                )
            )
    original_report = weekly_from_daily(query, tuple(originals))
    current_report = weekly_from_daily(query, tuple(selected))
    schedule, command, work = uuid4(), uuid4(), uuid4()
    now = monday + timedelta(days=8)
    original = daily.hashed(
        DailyCoveragePeriodResult.model_construct(
            id=uuid5(schedule, query.week.isoformat()),
            schedule_id=schedule,
            definition_fingerprint="a" * 64,
            week=query.week,
            report=original_report,
            created_at=now,
            event_id=uuid4(),
        )
    )
    reference = ReportVersionReference(id=original.id, fingerprint=original.fingerprint)
    day = revisions[-1].selected.day
    publish = ReportCorrectionChoice(
        plan_id=schedule,
        original=reference,
        expected_current=None,
        action="use_revision",
        day=day,
        work_id=work,
        expected_verified_fingerprint="b" * 64,
    )
    published = daily.hashed(
        StoredReportPublication.model_construct(
            id=uuid5(command, "aris.nova.report-publication"),
            namespace=IdentityNamespace(provider="slack", namespace="T"),
            revision=1,
            request=publish,
            definition_fingerprint=original.definition_fingerprint,
            week=query.week,
            selected_days=(
                SelectedReportDay(
                    day=day, work_id=work, revision_id=uuid4(), verified_fingerprint="b" * 64
                ),
            ),
            report=current_report,
            command_id=command,
            published_by=uuid4(),
            request_id="test-publication",
            published_at=now,
        )
    )
    return dict(
        selection=SelectedCoverageReport(original, published),
        expected=published.reference,
        days=tuple(selected),
        revisions=tuple(revisions),
        as_of=now,
    )


def test_exact_week_preserves_selected_sources_and_dispatches_scoped_totals(week):
    projection = compose_shared_week(**week)
    assert projection.selected == week["expected"] and projection.selected != projection.original
    assert projection == compose_shared_week(
        **{**week, "days": tuple(aggregate_daily_rollup(r) for r in reversed(week["days"]))}
    )
    assert projection == compose_shared_week(**week, previous=projection)
    previously = compose_shared_week(**{**week, "revisions": week["revisions"][:1]})
    assert projection == compose_shared_week(**week, previous=previously)
    with pytest.raises(ValueError, match="Keep the previously"):
        compose_shared_week(**{**week, "revisions": week["revisions"][1:]}, previous=previously)
    for idx, day in enumerate(projection.days):
        assert day.selected == week["selection"].report.days[idx]
        if idx not in (2, 4):
            assert (
                day.revision_fingerprint is None
                and day.durations == week["days"][idx].buckets[0].durations
            )

    # The real reader owns role/scope checks. Record the contract at this boundary
    # and verify that both scopes receive a final permission check.
    checked = []
    admin = ActorContext(actor_id=daily.C, request_id="access-fixture")
    member = ActorContext(actor_id=daily.B, request_id="access-fixture")

    class Reader:
        def require_report_in_transaction(self, db, actor, node, mode):
            checked.append((actor.actor_id, node, mode))
            if mode == "node" and actor != admin:
                raise DomainError("PERMISSION_DENIED", "Denied", 403)

        def report_in_transaction(self, db, actor, id, *, node_id, mode):
            assert id == projection.original.id
            self.require_report_in_transaction(db, actor, node_id, mode)
            return SimpleNamespace(
                version=week["selection"].version,
                original=projection.original,
                week=projection.query.week,
                timezone="UTC",
                verified_usage_microseconds=10_000_000 if actor == admin else 0,
            )

    reader = Reader()
    node = shared_week_usage_in_transaction(
        None, reader, admin, projection=projection, scope="node"
    )
    mine = shared_week_usage_in_transaction(
        None, reader, member, projection=projection, scope="mine"
    )
    assert (
        node.verified_microseconds == 58_000_000
        and node.selected_node_recorded_microseconds == 10_000_000
    )
    assert node.node_sampling.unverified_gpu_microseconds == 232_000_000
    assert mine.selected_verified_microseconds == 0 and mine.verified_microseconds == 60_000_000
    assert node.total_usage_microseconds is mine.total_usage_microseconds is None
    assert all(
        key not in mine.model_dump()
        for key in ("node_sampling", "selected_node_recorded_microseconds", "durations")
    )
    assert str(daily.A) not in mine.model_dump_json()
    assert (
        checked
        == [(admin.actor_id, "node-a", "node")] * 2 + [(member.actor_id, "node-a", "mine")] * 2
    )
    with pytest.raises(DomainError, match="Denied"):
        shared_week_usage_in_transaction(None, reader, member, projection=projection, scope="node")


def test_incomplete_repeated_or_stale_week_cannot_be_composed(week):
    days, revisions = week["days"], week["revisions"]
    for changes in (
        {"days": days[:-1]},
        {"days": (*days[:-1], days[0])},
        {"revisions": (revisions[0], revisions[0])},
        {"expected": ReportVersionReference(id=uuid4(), fingerprint="f" * 64)},
        {"as_of": week["as_of"] - timedelta(days=2)},
    ):
        with pytest.raises((ValueError, DomainError)):
            compose_shared_week(**{**week, **changes})
    stale = revisions[0].model_copy(update={"selected": revisions[1].selected})
    with pytest.raises(ValueError, match="differs from the selected reporting day"):
        compose_shared_week(**{**week, "revisions": (daily.hashed(stale),)})
