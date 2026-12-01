"""Daily thresholds share recorded attempts while member statistics remain private."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.intelligence.model_pricing import ModelPricing
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult
from aris.intelligence.model_workspace_schemas import AskModel
from aris.intelligence.workspace_budget_schemas import (
    SaveWorkspaceDailyBudget,
    WorkspaceDailyBudget,
    daily_budget_period,
)
from tests.test_model_workspace import members as members
from tests.test_model_workspace import models as models

WIRE = ModelRequest(instructions="Synthetic test", messages=(ModelMessage(role="user", text="Hi"),))


def save_budget(m, *, version=0, tokens=0, cost="0"):
    return m.service.save_daily_budget(
        m.actor,
        SaveWorkspaceDailyBudget(
            expected_version=version,
            settings=WorkspaceDailyBudget(
                timezone="America/New_York", daily_limit_tokens=tokens, daily_limit_usd=cost
            ),
        ),
    )


def submit(m, actor):
    request = AskModel(
        connection_id=m.connection.id, client_request_id=uuid4(), prompt="Synthetic question"
    )
    return m.service.submit(actor, request)[0], request


def complete_attempt(m, actor, run, *, usage=True):
    execution = m.service.claim(actor, run.id)
    invocation = m.service.begin_invocation(actor, run.id, 1, WIRE)
    result = ModelResult(
        outcome="completed",
        text="Synthetic answer",
        usage={"input_tokens": 100, "output_tokens": 20} if usage else {},
    )
    m.service.finish_invocation(invocation, result)
    m.service.finish_run(actor, run.id, expected_owner=execution.owner_id, answer=result.text)


def test_daily_calendar_uses_real_dst_days_and_settings_are_explicit():
    for now, hours in (
        (datetime(2026, 3, 8, 12, tzinfo=UTC), 23),
        (datetime(2026, 11, 1, 12, tzinfo=UTC), 25),
        (datetime(2026, 11, 2, 12, tzinfo=UTC), 24),
    ):
        start, end = daily_budget_period(now, "America/New_York")
        assert end - start == timedelta(hours=hours)
        assert start <= now < end
        assert daily_budget_period(end, "America/New_York")[0] == end
    assert WorkspaceDailyBudget().unlimited
    for wrong in (
        {"timezone": "not/a/zone"},
        {"daily_limit_tokens": True},
        {"daily_limit_usd": "NaN"},
        {"daily_limit_usd": "0.0000001"},
        {"daily_limit_tokens": -1},
    ):
        with pytest.raises(ValueError):
            WorkspaceDailyBudget(**wrong)


@pytest.mark.parametrize("threshold", ["tokens", "cost"])
def test_daily_budget_stops_new_and_queued_questions_preserves_replay_and_resets(
    models, monkeypatch, threshold
):
    m = models
    original = m.service.workspace(m.member_actor).budget.model_dump_json()
    assert original == '{"daily_limit_usd":"0"}'
    assert m.service.daily_budget(m.actor).version == 0
    assert "totals" not in m.service.daily_budget(m.member_actor).model_dump()
    with pytest.raises(DomainError) as denied:
        m.service.save_daily_budget(
            m.member_actor,
            SaveWorkspaceDailyBudget(expected_version=0, settings=WorkspaceDailyBudget()),
        )
    assert denied.value.status == 403
    m.connection = m.service.save_connection(
        m.actor,
        m.request.model_copy(
            update={
                "expected_version": 1,
                "credential": None,
                "pricing": ModelPricing(input_usd_per_million="2", output_usd_per_million="10"),
            }
        ),
    )
    configured = save_budget(
        m, tokens=120 if threshold == "tokens" else 0, cost="0.0004" if threshold == "cost" else "0"
    )
    assert configured.version == 1 and configured.can_start
    first, original_request = submit(m, m.member_actor)
    queued, _ = submit(m, m.actor)
    queued_execution = m.service.claim(m.actor, queued.id)
    complete_attempt(m, m.member_actor, first)
    status = m.service.daily_budget(m.actor)
    assert status.state == threshold.removesuffix("s") + "_limit"
    assert status.totals.known_input_tokens == 100 and status.totals.known_output_tokens == 20
    assert status.totals.known_cost_usd == Decimal("0.0004")
    replay, created = m.service.submit(m.member_actor, original_request)
    assert replay.state == "completed" and not created
    for actor in (m.actor, m.member_actor):
        with pytest.raises(DomainError) as blocked:
            submit(m, actor)
        assert blocked.value.code == "MODEL_DAILY_" + status.state.upper()
    with pytest.raises(DomainError) as blocked_queued:
        m.service.begin_invocation(m.actor, queued.id, 1, WIRE)
    assert blocked_queued.value.status == 429
    m.service.finish_run(
        m.actor,
        queued.id,
        expected_owner=queued_execution.owner_id,
        error_code=blocked_queued.value.code,
    )
    member = m.service.daily_budget(m.member_actor).model_dump()
    assert not member["can_start"] and "totals" not in member and "in_progress" not in member
    assert not m.service.workspace(m.actor).budget.unlimited
    with pytest.raises(RuntimeError, match="Saved workspace model budgets"):
        command.downgrade(Config("alembic.ini"), "0080")
    with m.service.sessions() as db:
        before = tuple(
            db.scalars(select(AuditEntry.id).where(AuditEntry.action == "model.daily_budget_saved"))
        )
    with monkeypatch.context() as patch:
        patch.setattr(
            "aris.intelligence.model_service.daily_budget_view",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("Synthetic rollback")),
        )
        with pytest.raises(RuntimeError, match="Synthetic rollback"):
            save_budget(m, version=1)
    assert m.service.daily_budget(m.actor).version == 1
    with m.service.sessions() as db:
        assert (
            tuple(
                db.scalars(
                    select(AuditEntry.id).where(AuditEntry.action == "model.daily_budget_saved")
                )
            )
            == before
        )
    m.clock[0] = status.end_at
    next_day = m.service.daily_budget(m.actor)
    assert next_day.can_start and next_day.totals.attempts == 0
    continuation = AskModel(
        connection_id=m.connection.id,
        client_request_id=uuid4(),
        prompt="Continue next day",
        conversation_id=first.conversation_id,
        expected_version=1,
    )
    resumed, created = m.service.submit(m.member_actor, continuation)
    assert created and resumed.turn_index == 2
    m.service.cancel(m.member_actor, resumed.id)
    unlimited = save_budget(m, version=1)
    assert unlimited.version == 2 and unlimited.state == "unlimited"


@pytest.mark.parametrize(
    "tokens,cost,has_usage,state",
    [
        (1000, "0", False, "usage_unverified"),
        (0, "1", True, "cost_unverified"),
        (0, "0", False, "unlimited"),
        (1000, "0", True, "available"),
    ],
)
def test_daily_missing_usage_only_blocks_the_selected_finite_threshold(
    models, tokens, cost, has_usage, state
):
    m = models
    save_budget(m, tokens=tokens, cost=cost)
    run, _ = submit(m, m.member_actor)
    complete_attempt(m, m.member_actor, run, usage=has_usage)
    view = m.service.daily_budget(m.actor)
    assert view.state == state
    assert view.totals.missing_cost_reports == 1
    if view.can_start:
        following, _ = submit(m, m.member_actor)
        m.service.cancel(m.member_actor, following.id)
    else:
        with pytest.raises(DomainError) as blocked:
            submit(m, m.member_actor)
        assert blocked.value.code == "MODEL_DAILY_" + state.upper()


def test_postgresql_daily_budget_edits_serialize_on_the_original_version(models):
    m = models
    if m.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL namespace admission locks")
    save_budget(m)

    def edit(tokens):
        try:
            return save_budget(m, version=1, tokens=tokens).version
        except DomainError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(edit, (100, 200))) == [2, 409]
    assert m.service.daily_budget(m.actor).settings.daily_limit_tokens in {100, 200}
