"""A monthly day opens the same adopted saved usage, without raw or interval reads."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event

from aris.apps.api.main import create_app
from aris.core.access.models import RoleBinding
from aris.core.contracts import DomainError
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.usage.monthly_service import MonthlyDayQuery, monthly_day, monthly_usage
from aris.modules.lyra.saved_daily_summary import SavedDailySummaryReader
from aris.modules.vega.models import AgentMessage
from aris.modules.vega.target_schemas import GpuInventoryLabel
from tests.test_model_saved_days import no_detail_reads
from tests.test_monthly_usage import fixture_surface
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


def selected(query, result, day):
    return MonthlyDayQuery(
        **query.model_dump(exclude={"expected_fingerprint"}),
        timezone=result.timezone,
        expected_day=next(row for row in result.days if row.day == day),
    )


class Labels:
    def labels_in_transaction(self, db, query):
        assert 1 <= len(query.gpu_uuids) <= 100
        return tuple(
            GpuInventoryLabel(
                gpu_uuid=id,
                node_id=node,
                index=index if node == "node-a" else index + 100,
                model="Fixture GPU",
            )
            for index, id in enumerate(query.gpu_uuids, 2)
            for node in ("node-a", "node-b")
        )


def test_monthly_day_uses_adopted_sources_after_retirement_and_hides_other_owners(
    corrections, settings
):
    state = corrections
    surface, tokens, query, _ = fixture_surface(state)
    surface.gpu_labels = Labels()
    original = monthly_usage(surface, tokens[0], "day-before", query)
    old = selected(query, original, state.original.week)
    add_usage(state, old.expected_day.day)
    pending = prepare(state, old.expected_day.day)
    work = ready(state, pending.result["work_id"])
    publish(state, "use_revision", work=work)
    with state.schedules.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    statements, guard = no_detail_reads(state.schedules.sessions)
    engine = state.schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", guard)
    try:
        result = monthly_usage(surface, tokens[0], "day-current", query)
        request = selected(query, result, state.original.week)
        statements.clear()
        detail = monthly_day(surface, tokens[0], "day-drilldown", request)
        assert detail.day == request.expected_day
        assert detail.day.recorded_microseconds > old.expected_day.recorded_microseconds
        assert (
            sum(row.recorded_microseconds for row in detail.gpus)
            == detail.day.recorded_microseconds
        )
        assert detail.gpus and all(row.index is not None and row.index < 100 for row in detail.gpus)
        assert '"owner_id"' not in detail.model_dump_json()
        assert len(statements) < 70, "One day must not reread all 31 calendar days"
        with pytest.raises(DomainError) as stale:
            monthly_day(surface, tokens[0], "day-stale", old)
        assert stale.value.status == 409
        other = monthly_usage(surface, tokens[1], "day-other", query)
        other_request = selected(query, other, state.original.week)
        empty = monthly_day(surface, tokens[1], "day-empty", other_request)
        assert empty.gpus == () and empty.day.recorded_microseconds == 0
        with pytest.raises(DomainError) as wrong_owner:
            monthly_day(surface, tokens[1], "day-wrong-owner", request)
        assert wrong_owner.value.status == 409
        app = create_app(
            settings,
            SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id=""),
            usage_history=surface,
        )
        with TestClient(app) as client:
            headers = {"Authorization": tokens[0]}
            body = request.model_dump(mode="json")
            response = client.post("/internal/usage/monthly/day", json=body, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["day"] == body["expected_day"]
            assert "no-store" in response.headers["cache-control"]
            assert '"owner_id"' not in response.text
            for extra in ({"owner_id": "another-user"}, {"month": "2026-11-02"}):
                assert (
                    client.post(
                        "/internal/usage/monthly/day", json={**body, **extra}, headers=headers
                    ).status_code
                    == 422
                )
            assert (
                client.post(
                    "/internal/usage/monthly/day?extra=1", json=body, headers=headers
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/internal/usage/monthly/day",
                    json={**body, "timezone": "Pacific/Honolulu"},
                    headers=headers,
                ).status_code
                == 409
            )
            assert (
                client.post(
                    "/internal/usage/monthly/day",
                    json={**body, "node_id": "node-b"},
                    headers=headers,
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/internal/usage/monthly/day",
                    json={**other_request.model_dump(mode="json"), "mode": "node"},
                    headers={"Authorization": tokens[1]},
                ).status_code
                == 403
            )
    finally:
        event.remove(engine, "before_cursor_execute", guard)


def test_monthly_day_rechecks_current_permissions_after_its_snapshot(corrections, monkeypatch):
    surface, tokens, query, _ = fixture_surface(corrections)
    result = monthly_usage(surface, tokens[1], "day-before-revocation", query)
    request = selected(query, result, corrections.original.week)
    sessions = surface.history.sessions
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Independent concurrent revocation requires native PostgreSQL")
    original = SavedDailySummaryReader.read_many_in_transaction
    revoked = False

    def read(self, db, actor, ids, **kwargs):
        nonlocal revoked
        value = original(self, db, actor, ids, **kwargs)
        if not revoked:
            revoked = True
            with sessions.begin() as other:
                other.execute(delete(RoleBinding).where(RoleBinding.user_id == str(actor.actor_id)))
        return value

    monkeypatch.setattr(SavedDailySummaryReader, "read_many_in_transaction", read)
    with pytest.raises(DomainError) as denied:
        monthly_day(surface, tokens[1], "day-revoked", request)
    assert revoked and denied.value.status == 403
