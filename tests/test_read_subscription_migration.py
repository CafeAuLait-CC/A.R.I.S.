"""Additive migration preserves old records; saved schedules cannot be silently downgraded."""

import hashlib
import json

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, update
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import Role, RoleBinding, User
from aris.core.audit import AuditEntry
from aris.core.events import DomainEvent
from aris.plugins.subscription_models import ReadSubscriptionRow, ReadSubscriptionRunRow
from tests.test_read_subscriptions import create, due, members, reminders, subscriptions

__all__ = ["members", "reminders", "subscriptions"]


def capture(t, keys=None):
    values = {}
    with t.service.sessions() as db:
        for model in (User, Role, RoleBinding, AuditEntry, DomainEvent):
            table = model.__table__
            rows = db.execute(select(table)).mappings()
            selected = {
                tuple(str(row[col.name]) for col in table.primary_key.columns): hashlib.sha256(
                    json.dumps(dict(row), sort_keys=True, default=str).encode()
                ).hexdigest()
                for row in rows
            }
            values[table.name] = (
                {key: value for key, value in selected.items() if key in keys[table.name]}
                if keys is not None
                else selected
            )
    return values


def test_empty_0104_roundtrip_preserves_original_business_rows_and_nonempty_refuses_downgrade(
    subscriptions, settings
):
    t = subscriptions
    original = capture(t)
    command.downgrade(Config("alembic.ini"), "0103")
    assert capture(t) == original
    command.upgrade(Config("alembic.ini"), "head")
    assert capture(t) == original
    command.check(Config("alembic.ini"))
    request = create(t)
    due(t, request)
    assert capture(t, original) == original
    with pytest.raises(RuntimeError, match="Saved workflow subscriptions prevent downgrade"):
        command.downgrade(Config("alembic.ini"), "0103")
    with t.service.sessions() as db:
        assert db.get(ReadSubscriptionRow, str(request.id)) is not None
        assert db.scalar(select(ReadSubscriptionRunRow)).state == "pending"
    assert capture(t, original) == original
    engine = t.service.sessions.kw["bind"]
    assert "read_workflow_subscription_runs" in inspect(engine).get_table_names()
    if engine.dialect.name == "postgresql":
        for model, field, value in (
            (ReadSubscriptionRow, "name", "Changed saved definition"),
            (ReadSubscriptionRunRow, "ordinal", 9),
        ):
            with (
                pytest.raises(DBAPIError, match="subscription definition is immutable"),
                engine.begin() as conn,
            ):
                conn.execute(update(model).values(**{field: value}))
