from dataclasses import dataclass, replace
from datetime import timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.retention_ledger_sources import changed_retention_days
from aris.modules.lyra.window_schemas import UsageWindowQuery
from tests.test_administration import NOW, admin_state
from tests.test_mapping_history import history_state
from tests.test_usage_derivations import derivations
from tests.test_usage_ledger import ledger
from tests.test_usage_reversals import adjustments, confirm, pending

__all__ = ["admin_state", "history_state", "derivations", "ledger", "adjustments"]


@dataclass(frozen=True)
class DaySource:
    query: UsageWindowQuery
    ledger: UsageLedgerHead
    gpu_uuids: tuple[str, ...]


def test_late_ledger_entries_hold_only_the_selected_day_and_gpu(adjustments):
    fixture = adjustments[0]
    service = fixture[0]
    first = adjustments[6]
    entry = service.exact(first.entries[0])
    node = entry.node_id
    gpu = entry.details.measurement.gpu_uuid
    empty = UsageLedgerHead(node_id=node, revision=0)
    start = NOW.replace(hour=0)
    source = DaySource(
        UsageWindowQuery(node_id=node, start_at=start, end_at=start + timedelta(days=1)),
        empty,
        (gpu,),
    )
    day = start.date()
    next_day = day + timedelta(days=1)
    tomorrow = replace(
        source,
        query=UsageWindowQuery(
            node_id=node, start_at=start + timedelta(days=1), end_at=start + timedelta(days=2)
        ),
    )
    with service.sessions() as db:
        assert changed_retention_days(db, node, {next_day: tomorrow, day: source}) == (day,)
        assert (
            changed_retention_days(db, node, {day: replace(source, gpu_uuids=("GPU-other",))}) == ()
        )
        selected = replace(source, ledger=first.head)
        assert changed_retention_days(db, node, {day: selected}, freeze_ledger=True) == ()
        with pytest.raises(DomainError, match="different ledger source"):
            changed_retention_days(db, node, {next_day: selected})
    assert confirm(adjustments, pending(adjustments)).state == "succeeded"
    with service.sessions() as db:
        week = {
            day + timedelta(days=i): replace(
                selected,
                query=UsageWindowQuery(
                    node_id=node,
                    start_at=start + timedelta(days=i),
                    end_at=start + timedelta(days=i + 1),
                ),
            )
            for i in range(7)
        }
        statements = []

        def collect(conn, cursor, statement, *args):
            statements.append(" ".join(statement.lower().split()))

        event.listen(db.get_bind(), "before_cursor_execute", collect)
        try:
            assert changed_retention_days(db, node, week, freeze_ledger=True) == (day,)
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", collect)
        assert sum("from usage_closed_ledger_boundaries" in sql for sql in statements) == 1
        assert sum("usage_ledger_entries.revision in (" in sql for sql in statements) == 1
        wrong = first.head.model_copy(update={"fingerprint": "0" * 64})
        with pytest.raises(DomainError, match="Ledger snapshot has different content"):
            changed_retention_days(
                db, node, {**week, next_day: replace(week[next_day], ledger=wrong)}
            )
        unknown = wrong.model_copy(update={"revision": 999})
        with pytest.raises(DomainError, match="Ledger snapshot has different content"):
            UsageLedgerRepository(db).require_open_day_heads(node, (unknown,))
        if db.get_bind().dialect.name == "postgresql":
            # A writer on another connection cannot insert a new entry between
            # the retirement decision and the removal of the source rows.
            with pytest.raises(DBAPIError) as pending_lock, service.sessions.begin() as writer:
                UsageLedgerRepository(writer).lock("node", node, timeout_ms=50)
            assert pending_lock.value.orig.sqlstate == "55P03"
    with service.sessions.begin() as writer:
        UsageLedgerRepository(writer).lock("node", node, timeout_ms=50)
