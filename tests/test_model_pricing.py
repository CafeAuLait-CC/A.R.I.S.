"""Configured prices are immutable per-attempt estimates with honest missing reports."""

import csv
import io
from datetime import timedelta
from decimal import Decimal

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from aris.core.contracts import DomainError
from aris.intelligence.model_pricing import ModelPricing
from aris.intelligence.model_records import ModelConnectionRow, ModelInvocationRow
from aris.intelligence.model_schemas import ModelMessage, ModelRequest, ModelResult, ModelUsage
from aris.interfaces.members.model_usage_export import usage_csv
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import ask
from tests.test_model_workspace import models as models


def price(input="2", output="10"):
    return ModelPricing(input_usd_per_million=input, output_usd_per_million=output)


def save(m, **changes):
    result = m.service.save_connection(
        m.actor,
        m.request.model_copy(
            update={"expected_version": m.connection.version, "credential": None, **changes}
        ),
    )
    m.connection = result
    return result


def start(m):
    (run, _), _ = ask(m)
    m.service.claim(m.member_actor, run.id)
    identifier = m.service.begin_invocation(
        m.member_actor,
        run.id,
        1,
        ModelRequest(instructions="Fixture", messages=(ModelMessage(role="user", text="Hello"),)),
    )
    return run, identifier


def finish(m, run, identifier, *, missing=False, failed=False):
    m.service.finish_invocation(
        identifier,
        ModelResult(
            outcome="failed" if failed else "completed",
            text="Fixture answer" if not failed else "",
            error_code="provider_unavailable" if failed else None,
            usage=ModelUsage(input_tokens=100, output_tokens=None if missing else 20),
        ),
    )
    m.service.finish_run(
        m.member_actor,
        run.id,
        expected_owner=m.member,
        error_code="provider_unavailable" if failed else None,
    )


def test_flat_price_precision_zero_missing_and_cache_input_semantics():
    assert price().estimate(ModelUsage(input_tokens=100, output_tokens=20)) == Decimal("0.0004")
    assert price().estimate(
        ModelUsage(input_tokens=100, output_tokens=20, cached_input_tokens=50)
    ) == Decimal("0.0004")
    assert price("0", "0").estimate(ModelUsage(input_tokens=0, output_tokens=0)) == 0
    assert price("0", "0").estimate(ModelUsage(input_tokens=100)) is None
    assert price("0.0005", "0").estimate(ModelUsage(input_tokens=1, output_tokens=0)) == Decimal(
        "0.000000000"
    )
    assert price("0.0015", "0").estimate(ModelUsage(input_tokens=1, output_tokens=0)) == Decimal(
        "0.000000002"
    )
    assert price("1000000", "1000000").estimate(
        ModelUsage(input_tokens=10**12, output_tokens=10**12)
    ) == Decimal("2000000000000")
    for value in ("-1", "NaN", "Infinity", "0.0000001", "1000001", True):
        with pytest.raises(ValidationError):
            price(value)


def test_attempt_keeps_old_rates_after_edit_and_old_client_preserves_price(models):
    m = models
    original = save(m, pricing=price())
    assert original.pricing == price()
    assert m.service.workspace(m.member_actor).connections[0].pricing is None
    run, identifier = start(m)
    with m.manager.sessions() as db:
        row = db.get(ModelInvocationRow, str(identifier))
        assert ModelPricing.model_validate_json(row.pricing_snapshot) == price()
        assert row.state == "started" and row.cost_usd is None
    save(m, pricing=price("20", "100"))
    finish(m, run, identifier)
    # The old save contract omits pricing entirely, so renaming cannot erase the rates.
    assert save(m, label="Renamed").pricing == price("20", "100")
    with pytest.raises(DomainError) as review:
        save(m, configuration=m.request.configuration.model_copy(update={"model": "different"}))
    assert review.value.code == "MODEL_PRICING_REVIEW_REQUIRED"
    next_run, next_identifier = start(m)
    finish(m, next_run, next_identifier, failed=True)
    m.clock[0] += timedelta(seconds=1)
    value = m.service.usage(m.member_actor, m.clock[0] - timedelta(days=1), m.clock[0])
    assert value.budget.unlimited and value.totals.attempts == 2 and value.totals.failed == 1
    assert value.totals.full_cost_usd == Decimal("0.0044")
    assert value.totals.cost_basis == "configured_estimate"
    own = m.service.conversation_usage(m.member_actor, run.conversation_id)
    assert own.totals.full_cost_usd == Decimal("0.0004")
    with pytest.raises(DomainError) as denied:
        m.service.conversation_usage(m.actor, run.conversation_id)
    assert denied.value.status == 404
    rows = list(csv.DictReader(io.StringIO(usage_csv(value, m.clock[0]).content.lstrip("\ufeff"))))
    assert rows[0]["cost_basis"] == "configured_estimate"
    assert Decimal(rows[0]["complete_cost_usd"]) == Decimal("0.0044")
    assert save(m, clear_pricing=True).pricing is None
    with m.manager.sessions() as db:
        assert db.get(ModelInvocationRow, str(identifier)).cost_usd == Decimal("0.0004")


def test_unpriced_partial_and_interrupted_attempts_stay_unknown_and_member_cannot_edit(models):
    m = models
    with pytest.raises(DomainError) as denied:
        m.service.save_connection(m.member_actor, m.request.model_copy(update={"pricing": price()}))
    assert denied.value.status == 403
    with pytest.raises(ValidationError):
        m.request.model_copy(update={"pricing": price(), "clear_pricing": True}).model_validate(
            {**m.request.model_dump(), "pricing": price().model_dump(), "clear_pricing": True}
        )
    run, identifier = start(m)
    finish(m, run, identifier)
    save(m, pricing=price("0", "0"))
    run, identifier = start(m)
    finish(m, run, identifier, missing=True)
    run, identifier = start(m)
    finish(m, run, identifier)
    run, identifier = start(m)
    assert m.service.recover() == 1
    m.clock[0] += timedelta(seconds=1)
    result = m.service.usage(m.member_actor, m.clock[0] - timedelta(days=1), m.clock[0])
    assert result.totals.attempts == 4 and result.totals.missing_cost_reports == 3
    assert result.totals.known_cost_usd == 0 and result.totals.full_cost_usd is None
    assert result.totals.cost_basis == "configured_estimate"
    with m.manager.sessions() as db:
        row = db.get(ModelInvocationRow, str(identifier))
        assert row.state == "interrupted" and row.cost_usd is None and row.pricing_snapshot


def test_nonempty_migration_keeps_old_history_and_retained_price_blocks_downgrade(models):
    m = models
    run, identifier = start(m)
    finish(m, run, identifier)
    cfg = Config("alembic.ini")
    with m.manager.sessions() as db:
        before = db.get(ModelInvocationRow, str(identifier)).usage_report
    command.downgrade(cfg, "0074")
    command.upgrade(cfg, "head")
    command.check(cfg)
    with m.manager.sessions() as db:
        row = db.get(ModelInvocationRow, str(identifier))
        assert row.usage_report == before and row.cost_usd is None and row.pricing_snapshot is None
        assert db.get(ModelConnectionRow, str(m.connection.id)).pricing is None
    with pytest.raises(IntegrityError):
        with m.manager.sessions.begin() as db:
            db.execute(
                text("UPDATE model_connections SET pricing='' WHERE id=:id"),
                {"id": str(m.connection.id)},
            )
    save(m, pricing=price())
    with pytest.raises(RuntimeError, match="Retained model pricing"):
        command.downgrade(cfg, "0074")
    # Even after the current price is cleared, the immutable attempt snapshot prevents loss.
    run, identifier = start(m)
    finish(m, run, identifier)
    save(m, clear_pricing=True)
    with pytest.raises(RuntimeError, match="Retained model pricing"):
        command.downgrade(cfg, "0074")
