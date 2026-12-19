"""A saved month stays useful after raw retirement, without inventing missing usage."""

import csv
import io
from datetime import date, timedelta
from html.parser import HTMLParser
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, event

from aris.apps.api.main import create_app
from aris.core.access.models import RoleBinding
from aris.core.contracts import DomainError
from aris.interfaces.commands.auth import BoundSubjectTokens, UserTokenBinding
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.usage.monthly_export import monthly_usage_csv, monthly_usage_html
from aris.interfaces.usage.monthly_service import MonthlyUsageQuery, monthly_usage
from aris.interfaces.usage.service import UsageHistorySurface
from aris.modules.lyra.saved_daily_summary import SavedDailySummaryReader
from aris.modules.lyra.usage_history_service import UsageHistoryService
from aris.modules.lyra.window_reader import UsageWindowReader
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.coverage_schedule_reader import CoverageScheduleReader
from aris.modules.nova.saved_day_reader import selected_saved_days
from aris.modules.vega.models import AgentMessage
from tests.test_model_saved_days import no_detail_reads, own_subjects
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
]


def fixture_surface(state):
    sessions, clock = state.schedules.sessions, state.schedules.clock
    subjects = own_subjects(sessions)
    own = subjects[str(state.definition.calendar.owner_id)]
    other = next(actor for actor in subjects.values() if actor != own)
    tokens = (str(uuid4()), str(uuid4()))
    reader = CoverageScheduleReader(
        sessions, (state.definition.id,), clock=clock, include_node_for_personal=True
    )
    surface = UsageHistorySurface(
        UsageHistoryService(sessions, clock=clock),
        BoundSubjectTokens(
            [
                UserTokenBinding(subject=own.subject, token=SecretStr(tokens[0])),
                UserTokenBinding(subject=other.subject, token=SecretStr(tokens[1])),
            ],
            reserved_tokens=[],
        ),
        ("node-a",),
        saved_windows=UsageWindowReader(sessions, personal_node_projection=True, clock=clock),
        coverage_plans=reader,
    )
    query = MonthlyUsageQuery(node_id="node-a", month=state.original.week.replace(day=1))
    return surface, tuple("Bearer " + token for token in tokens), query, other


class ReportTable(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.rows = []
        self.row = self.cell = None
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in {"td", "th"}:
            self.cell = ""

    def handle_data(self, data):
        if self.cell is not None:
            self.cell += data

    def handle_endtag(self, tag):
        if tag in {"td", "th"}:
            self.row.append(self.cell)
            self.cell = None
        elif tag == "tr":
            self.rows.append(self.row)
            self.row = None


def test_month_uses_saved_revised_days_after_raw_retirement_and_unknowns_stay_blank(
    corrections, settings
):
    state = corrections
    surface, tokens, query, other = fixture_surface(state)
    before = monthly_usage(surface, tokens[0], "month-original", query)
    assert before.saved_days == 7 and len(before.days) == 30
    assert before.days[0].state == "not_saved" and before.days[0].recorded_microseconds is None
    assert before.days[-1].state == "not_saved" and before.total_usage_microseconds is None
    this_month = state.schedules.clock().date().replace(day=1)
    pending_month = monthly_usage(
        surface, tokens[0], "month-current", query.model_copy(update={"month": this_month})
    )
    assert pending_month.days[-1].state == "not_closed"
    assert pending_month.recorded_microseconds is None
    for month, count in ((date(2024, 2, 1), 29), (date(2026, 8, 1), 31)):
        missing = monthly_usage(
            surface, tokens[0], "month-missing", query.model_copy(update={"month": month})
        )
        assert len(missing.days) == count and missing.recorded_microseconds is None
    first = before.days[15]
    assert first.day == state.original.week and first.version.source == "original"
    add_usage(state, first.day)
    pending = prepare(state, first.day)
    work = ready(state, pending.result["work_id"])
    assert (
        monthly_usage(surface, tokens[0], "month-prepared", query).fingerprint == before.fingerprint
    )
    published = publish(state, "use_revision", work=work)
    with state.schedules.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    statements, guard = no_detail_reads(state.schedules.sessions)
    engine = state.schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", guard)
    try:
        current = monthly_usage(surface, tokens[0], "month-published", query)
        empty = monthly_usage(surface, tokens[1], "month-other", query)
        assert len(statements) < 170, "One month must not issue per-day directory reads"
        assert current.days[15].version.reference == published.reference
        assert current.recorded_microseconds > before.recorded_microseconds
        assert current.days[15].snapshot_id != first.snapshot_id
        assert empty.saved_days == 7 and empty.recorded_microseconds == 0
        assert empty.days[0].recorded_microseconds is None
        assert empty.days[15].recorded_microseconds == 0
        assert '"owner_id"' not in current.model_dump_json()
        rows = list(csv.DictReader(io.StringIO(monthly_usage_csv(empty).decode("utf-8-sig"))))
        assert len(rows) == 30 and rows[0]["recorded_microseconds"] == ""
        assert rows[15]["recorded_microseconds"] == "0"
        report = monthly_usage_html(empty).decode()
        table = ReportTable(report).rows
        assert len(table) == 31 and table[1][1:4] == ["—"] * 3
        assert table[16][1] == "0" and "暂无汇总" in table[1]
        assert "本人用量" in report and empty.timezone in report
        assert "不能用作当前剩余额度或预约依据" in report
        assert not any(tag in report.lower() for tag in ("<script", "<link", "<iframe", "<img"))
        untrusted = empty.model_copy(update={"node_id": '<img/src=x/onerror="alert(1)">'})
        escaped = monthly_usage_html(untrusted).decode()
        assert '<img/src=x/onerror="alert(1)">' not in escaped
        assert "&lt;img/src=x/onerror=&quot;alert(1)&quot;&gt;" in escaped
        app = create_app(
            settings,
            SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id=""),
            usage_history=surface,
        )
        with TestClient(app) as client:
            response = client.post(
                "/internal/usage/monthly/query",
                json=query.model_dump(mode="json"),
                headers={"Authorization": tokens[1]},
            )
            assert response.status_code == 200, response.text
            assert response.json()["fingerprint"] == empty.fingerprint
            exported = client.post(
                "/internal/usage/monthly/csv",
                json={**query.model_dump(mode="json"), "expected_fingerprint": empty.fingerprint},
                headers={"Authorization": tokens[1]},
            )
            assert exported.status_code == 200 and exported.content == monthly_usage_csv(empty)
            readable = client.post(
                "/internal/usage/monthly/html",
                json={**query.model_dump(mode="json"), "expected_fingerprint": empty.fingerprint},
                headers={"Authorization": tokens[1]},
            )
            assert readable.status_code == 200 and readable.content == monthly_usage_html(empty)
            assert readable.headers["content-type"].startswith("text/html")
            assert "attachment" in readable.headers["content-disposition"]
            assert "no-store" in readable.headers["cache-control"]
            assert "script-src 'none'" in readable.headers["content-security-policy"]
            assert "style-src 'unsafe-inline'" in readable.headers["content-security-policy"]
            assert (
                client.post(
                    "/internal/usage/monthly/html",
                    json=query.model_dump(mode="json"),
                    headers={"Authorization": tokens[1]},
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/internal/usage/monthly/html",
                    json={
                        **query.model_dump(mode="json"),
                        "expected_fingerprint": before.fingerprint,
                    },
                    headers={"Authorization": tokens[0]},
                ).status_code
                == 409
            )
            stale = client.post(
                "/internal/usage/monthly/csv",
                json={**query.model_dump(mode="json"), "expected_fingerprint": before.fingerprint},
                headers={"Authorization": tokens[0]},
            )
            assert stale.status_code == 409
            for extra in (
                {"owner_id": str(other.subject.external_id)},
                {"month": "2026-11-02"},
                {"limit": 365},
            ):
                assert (
                    client.post(
                        "/internal/usage/monthly/query",
                        json={**query.model_dump(mode="json"), **extra},
                        headers={"Authorization": tokens[0]},
                    ).status_code
                    == 422
                )
            assert (
                client.post(
                    "/internal/usage/monthly/query?x=1",
                    json=query.model_dump(mode="json"),
                    headers={"Authorization": tokens[0]},
                ).status_code
                == 422
            )
    finally:
        event.remove(engine, "before_cursor_execute", guard)


def test_month_rechecks_current_permissions_in_a_fresh_transaction(corrections, monkeypatch):
    state = corrections
    surface, tokens, query, other = fixture_surface(state)
    sessions = state.schedules.sessions
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Independent concurrent revocation requires native PostgreSQL")
    original = SavedDailySummaryReader.read_many_in_transaction
    done = False

    def read(self, db, actor, ids, **kwargs):
        nonlocal done
        value = original(self, db, actor, ids, **kwargs)
        if not done:
            done = True
            with sessions.begin() as current:
                current.execute(
                    delete(RoleBinding).where(RoleBinding.user_id == str(actor.actor_id))
                )
        return value

    monkeypatch.setattr(SavedDailySummaryReader, "read_many_in_transaction", read)
    with pytest.raises(DomainError) as revoked:
        monthly_usage(surface, tokens[1], "month-revoked", query)
    assert done and revoked.value.status == 403


def test_month_rejects_other_node_and_node_view_without_administration(corrections):
    surface, tokens, query, _ = fixture_surface(corrections)
    for denied in (
        query.model_copy(update={"mode": "node"}),
        query.model_copy(update={"node_id": "node-b"}),
    ):
        with pytest.raises(DomainError) as error:
            monthly_usage(surface, tokens[1], "month-denied", denied)
        assert error.value.status == 403
    for month in ("2026-11-02", "1969-01-01", "9999-01-01"):
        with pytest.raises(ValidationError):
            MonthlyUsageQuery(node_id="node-a", month=month)
    with surface.history.sessions() as db, pytest.raises(DomainError) as invalid:
        selected_saved_days(
            surface.coverage_plans,
            db,
            corrections.actor,
            "node-a",
            tuple(date(2026, 11, 1) + timedelta(days=i) for i in range(32)),
            mode="mine",
        )
    assert invalid.value.status == 422


def test_current_week_batches_saved_snapshots_without_skipping_validation(corrections, monkeypatch):
    ids = tuple(row.snapshot_id for row in corrections.original.report.days)
    assert len(ids) == 7
    with corrections.schedules.sessions() as db:
        snapshots = UsageWindowRepository(db)
        expected = {id: snapshots.get(id) for id in ids[:6]}
        assert all(expected.values())
        statements = []
        connection = db.connection()

        @event.listens_for(connection, "before_cursor_execute")
        def capture(conn, cursor, sql, *args):
            statements.append(sql)

        assert snapshots.current_days(()) == {}
        with pytest.raises(ValueError):
            snapshots.current_days(ids)
        with pytest.raises(ValueError):
            snapshots.current_days((ids[0], ids[0]))
        assert not statements
        assert snapshots.current_days(tuple(reversed(ids[:6]))) == expected
        assert len(statements) == 1
        assert snapshots.current_days((uuid4(),)) == {}
        decode = snapshots._decode

        def corrupt_one(id, row):
            if id == ids[2]:
                row = dict(row, fingerprint="0" * 64)
            return decode(id, row)

        monkeypatch.setattr(snapshots, "_decode", corrupt_one)
        with pytest.raises(DomainError) as invalid:
            snapshots.current_days(ids[:6])
        assert invalid.value.code == "DEPENDENCY_UNAVAILABLE"
