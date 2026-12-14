"""Discover actual later postings without preparing or adopting a report revision."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select

from aris.core.access.models import RoleBinding
from aris.core.contracts import DomainError
from aris.modules.nova import report_correction_sources as sources
from aris.modules.nova.report_correction_models import ReportCorrectionWorkRow, ReportPublicationRow
from aris.modules.nova.report_correction_schemas import (
    ReportLedgerChangeQuery,
    ReportVersionReference,
)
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
    "corrections",
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
]


def query(p):
    original = ReportVersionReference(id=p.original.id, fingerprint=p.original.fingerprint)
    return ReportLedgerChangeQuery(
        plan_id=p.definition.id,
        original=original,
        selected=p.current.reference if p.current else original,
    )


def read(p, value=None):
    with p.schedules.sessions() as db:
        return p.work.sources.ledger_changes_in_transaction(db, p.actor, value or query(p))


def test_actual_later_postings_are_found_then_confirmed_revision_removes_only_the_selected_day(
    corrections,
):
    p = corrections
    initial = read(p)
    assert initial.changed_days == ()
    assert initial.checked_days == tuple(day.day for day in p.original.report.days)
    first, second = p.original.week, p.original.week + timedelta(days=2)
    add_usage(p, first)
    add_usage(p, second)
    statements = []

    def sql(_conn, _cursor, statement, *_):
        statements.append(statement)

    engine = p.schedules.sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", sql)
    try:
        found = read(p)
    finally:
        event.remove(engine, "before_cursor_execute", sql)
    assert found.changed_days == (first, second)
    assert not any(
        s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements
    )
    assert not any("agent_messages" in s for s in statements), (
        "Discovery must not query raw packets"
    )
    with p.schedules.sessions() as db:
        assert db.scalar(select(ReportCorrectionWorkRow.id)) is None
        assert db.scalar(select(ReportPublicationRow.id)) is None
    old_query = query(p)
    work = ready(p, prepare(p, first).result["work_id"])
    publish(p, "use_revision", work=work)
    assert read(p).changed_days == (second,), "The adopted day uses its actual newer ledger anchor"
    with pytest.raises(DomainError) as stale:
        read(p, old_query)
    assert stale.value.code == "CONFLICT"


def test_wrong_selected_version_and_missing_exact_day_source_do_not_report_unchanged(
    corrections, monkeypatch
):
    p = corrections
    value = query(p).model_copy(
        update={"selected": ReportVersionReference(id=uuid4(), fingerprint="f" * 64)}
    )

    def no_read(*_, **__):
        pytest.fail("A stale selected report reached saved day sources")

    with monkeypatch.context() as patch:
        patch.setattr(sources, "retained_day_sources_in_transaction", no_read)
        with pytest.raises(DomainError) as stale:
            read(p, value)
        assert stale.value.code == "CONFLICT"
    monkeypatch.setattr(sources, "retained_day_sources_in_transaction", lambda *_, **__: {})
    with pytest.raises(DomainError) as missing:
        read(p)
    assert missing.value.code == "DEPENDENCY_UNAVAILABLE"


@pytest.mark.parametrize("change", ["publication", "permission"])
def test_postgres_read_rechecks_committed_report_selection_and_grants(
    corrections, monkeypatch, change
):
    p = corrections
    if p.schedules.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("Needs independent PostgreSQL read-committed source/grant transactions")
    day = p.original.week
    add_usage(p, day)
    work = ready(p, prepare(p, day).result["work_id"])
    original = sources.changed_retention_days

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "publication":
            publish(p, "use_revision", work=work)
        else:
            with p.schedules.sessions.begin() as db:
                db.execute(delete(RoleBinding).where(RoleBinding.id == p.binding))
        return result

    monkeypatch.setattr(sources, "changed_retention_days", changed)
    with pytest.raises(DomainError) as rejected:
        read(p)
    assert rejected.value.code == ("CONFLICT" if change == "publication" else "PERMISSION_DENIED")
