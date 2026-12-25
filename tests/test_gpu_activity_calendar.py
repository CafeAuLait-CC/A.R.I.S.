from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select

from aris.core.access.models import Permission, RoleBinding, RolePermission
from aris.core.contracts import DomainError
from aris.modules.lyra.general_usage import GeneralUsageService
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.gpu_activity import ActivityQuery, _combine, gpu_activity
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
    report_portal,
)

__all__ = [
    "admin_state",
    "corrections",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
]


def allow_activity(p):
    with p.schedules.sessions.begin() as db:
        role = db.scalar(
            select(RoleBinding.role_id).where(
                RoleBinding.user_id == str(p.actor.actor_id), RoleBinding.scope_id == "node-a"
            )
        )
        perm = db.scalar(select(Permission.id).where(Permission.name == "usage.read_general"))
        if not perm:
            perm = str(uuid4())
            db.add(Permission(id=perm, name="usage.read_general"))
            db.flush()
        if not db.scalar(
            select(RolePermission.role_id).where(
                RolePermission.role_id == role, RolePermission.permission_id == perm
            )
        ):
            db.add(RolePermission(role_id=role, permission_id=perm))
    return perm


def test_activity_portal_only_returns_anonymous_totals(corrections, settings):
    allow_activity(corrections)
    with report_portal(corrections, settings) as (client, headers, _):
        media = "application/vnd.aris.gpu-activity+json"
        headers = {**headers, "Accept": media}
        path = "/account/general"
        response = client.post(path, json={}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == media
        data = response.json()
        assert set(data) == {"timezone", "node_count", "days", "years"}
        assert len(data["days"]) == 365 and data["node_count"] == 1
        assert all(set(row) == {"day", "recorded_microseconds", "partial"} for row in data["days"])
        year = corrections.original.week.year
        assert year in data["years"]
        year_result = client.post(path, json={"year": year}, headers=headers)
        assert year_result.status_code == 200
        selected = year_result.json()["days"]
        assert selected[0]["day"] == f"{year}-01-01"
        assert selected[-1]["day"] == min(data["days"][-1]["day"], f"{year}-12-31")
        for invalid in (True, str(year), year - 1, data["years"][0] + 1):
            assert client.post(path, json={"year": invalid}, headers=headers).status_code == 422
        assert client.post(path, json={"node_id": "node-a"}, headers=headers).status_code == 422
        assert client.post(path + "?gpu=1", json={}, headers=headers).status_code == 422
        client.cookies.clear()
        assert client.post(path, json={}, headers=headers).status_code in (401, 403)


def test_anonymous_activity_tracks_adopted_days_and_permissions(corrections):
    p = corrections
    sessions = p.schedules.sessions
    reader = CoverageScheduleReader(sessions, (p.definition.id,), clock=p.schedules.clock)
    usage = GeneralUsageService(sessions, clock=p.schedules.clock)

    def read():
        return gpu_activity(reader, usage, p.actor, ("node-a",), ActivityQuery())

    perm = allow_activity(p)
    before = read()
    assert len(before.days) == 365 and before.node_count == 1
    assert before.days[0].recorded_microseconds is None
    assert str(p.actor.actor_id) not in before.model_dump_json()
    day = p.original.week
    add_usage(p, day)
    pending = prepare(p, day)
    work = ready(p, pending.result["work_id"])
    assert read() == before
    publish(p, "use_revision", work=work)
    statements, guard = no_detail_reads(sessions)
    engine = sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", guard)
    try:
        after = read()
    finally:
        event.remove(engine, "before_cursor_execute", guard)
    assert len(statements) < 60

    def value(result):
        return next(row.recorded_microseconds for row in result.days if row.day == day) or 0

    assert value(after) > value(before)
    with sessions.begin() as db:
        db.execute(delete(RolePermission).where(RolePermission.permission_id == perm))
    with pytest.raises(DomainError, match="No accessible"):
        read()


def test_combined_activity_does_not_replace_unknown_dates_with_zero():
    day = date(2024, 2, 29)
    zero = {day: (0, False)}
    recorded = {day: (4000000, False)}
    partial = {day: (2000000, True)}
    assert _combine(day, [zero, zero]).recorded_microseconds == 0
    assert _combine(day, [recorded, {}]).recorded_microseconds is None
    assert _combine(day, [zero, {day: (0, True)}]).recorded_microseconds is None
    result = _combine(day, [recorded, partial])
    assert result.partial and result.recorded_microseconds == 6000000


def test_calendar_years_include_old_reports_and_leap_days(corrections):
    p = corrections
    allow_activity(p)
    sessions = p.schedules.sessions
    original = p.original.week
    leap = (original.year // 4 + 1) * 4

    def clock():
        return datetime(leap + 1, 1, 1, 12, tzinfo=UTC)

    reader = CoverageScheduleReader(sessions, (p.definition.id,), clock=clock)
    usage = GeneralUsageService(sessions, clock=clock)

    def read(year):
        return gpu_activity(reader, usage, p.actor, ("node-a",), ActivityQuery(year=year))

    rolling = read(None)
    assert len(rolling.days) == 365
    assert rolling.years == tuple(range(leap, original.year - 1, -1))
    old = read(original.year)
    assert any(d.recorded_microseconds for d in old.days)
    assert old.days[-1].day == date(original.year, 12, 31)
    full = read(leap)
    assert len(full.days) == 366
    assert full.days[59].day == date(leap, 2, 29)
    assert full.days[-1].day == date(leap, 12, 31)
