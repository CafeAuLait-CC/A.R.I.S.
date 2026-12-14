from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.core.events import DomainEvent, OutboxEntry
from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
from aris.modules.lyra.coverage_fragment_repo import CoverageFragmentRepository
from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
from aris.modules.lyra.ledger_window_service import LedgerWindowReader
from aris.modules.lyra.models import UsageCoverageManifestRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.vega.models import AgentMessage
from tests.test_processing_coverage import (
    adjustments,
    admin_state,
    closed,
    consumer,
    coverage,
    derivations,
    history_state,
    incoming,
    ledger,
    partition_recording,
)
from tests.test_trace_consumer import CONTEXT
from tests.test_usage_ledger import POST

__all__ = [
    "admin_state",
    "adjustments",
    "closed",
    "consumer",
    "coverage",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
]


@pytest.fixture
def fragments(coverage):
    coverage.service.configuration = coverage.service.configuration.model_copy(
        update={"method": "indexed_sampled_residency_edges"}
    )
    return CoverageFragmentService(coverage.service), coverage


def counts(service):
    with service.sessions() as db:
        return tuple(
            db.scalar(select(func.count()).select_from(model))
            for model in (
                CoverageFragmentRow,
                UsageCoverageManifestRow,
                DomainEvent,
                OutboxEntry,
                AuditEntry,
            )
        )


def test_compact_capture_freezes_pending_input_then_records_new_head_without_large_manifest(
    fragments,
):
    service, state = fragments
    request = incoming(state)
    before = counts(service)
    original = service.record(CONTEXT, request)
    assert not original.duplicate
    assert original.stored.fragment.unknown_gpu_microseconds == 30_000_000
    assert tuple(a - b for a, b in zip(counts(service), before, strict=True)) == (1, 0, 1, 1, 1)
    assert service.record(CONTEXT, request) == original.model_copy(update={"duplicate": True})
    assert counts(service) == tuple(a + b for a, b in zip(before, (1, 0, 1, 1, 1), strict=True))
    state.writer.record(POST, state.incoming)
    known = service.record(CONTEXT, incoming(state))
    assert known.stored.fragment.recorded_microseconds == 30_000_000
    assert known.stored.fragment.locally_complete
    assert not known.stored.fragment.source_prefix_complete
    assert not known.stored.fragment.quota_usage_available
    assert service.exact(request.id) == original.stored
    with service.sessions.begin() as db:
        db.execute(delete(AgentMessage))
    assert service.exact(known.stored.request.id) == known.stored
    assert len(canonical_trace(known.stored).encode()) < 10000


def test_fragment_failure_rolls_back_capture_inside_callers_transaction(fragments, monkeypatch):
    service, state = fragments
    before = counts(service)

    def fail(*args):
        raise RuntimeError("interrupted fragment append")

    with service.sessions() as db, monkeypatch.context() as patch:
        patch.setattr(CoverageFragmentRepository, "append", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            service.record_in_transaction(db, CONTEXT, incoming(state))
        db.commit()
    assert counts(service) == before
    assert not service.record(CONTEXT, incoming(state)).duplicate


@pytest.mark.parametrize("widen_seconds", (0, 5))
def test_fixed_fragment_reuses_only_exact_analysis_view_and_matches_full_read(
    fragments, monkeypatch, widen_seconds
):
    service, state = fragments
    state.writer.record(POST, state.incoming)
    request = incoming(state)
    request = request.model_copy(
        update={"start_at": request.start_at - timedelta(seconds=widen_seconds)}
    )
    before = counts(service)
    reads = []
    original_read = LedgerWindowReader.read_in_transaction

    def read(reader, db, query, **options):
        reads.append(query)
        return original_read(reader, db, query, **options)

    def capture():
        with service.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            value = service.record_in_transaction(db, CONTEXT, request, fixed_snapshot=True)
            db.rollback()
            return value.stored.fragment

    with monkeypatch.context() as patch:
        patch.setattr(LedgerWindowReader, "read_in_transaction", read)
        actual = capture()
        optimized_reads = tuple(reads)
        analysis = service.coverage._analysis_and_ledger

        def separate(*args, **kwargs):
            value, _ = analysis(*args, **kwargs)
            return value, None

        # Original full-window reads must produce the identical source/ledger/
        # analysis fingerprints and unknown edges, without any committed output.
        patch.setattr(service.coverage, "_analysis_and_ledger", separate)
        reads.clear()
        expected = capture()
        # PostgreSQL's fixed snapshot can also reuse dependency-head proofs.
        # Compare the one full-window read this change owns, on either backend.
        assert len(reads) >= 2
        assert len(optimized_reads) == len(reads) - (0 if widen_seconds else 1)
    assert actual == expected and actual.recorded_microseconds == 30_000_000
    assert counts(service) == before


def test_fragment_rejects_changed_request_stale_head_and_inconsistent_storage(fragments):
    service, state = fragments
    request = incoming(state)
    original = service.record(CONTEXT, request)
    before = counts(service)
    with pytest.raises(DomainError, match="different input"):
        service.record(
            CONTEXT, request.model_copy(update={"expected_attestation_fingerprint": "0" * 64})
        )
    assert counts(service) == before
    state.writer.record(POST, state.incoming)
    before = counts(service)
    with pytest.raises(DomainError, match="current committed ledger"):
        service.record(CONTEXT, request.model_copy(update={"id": uuid4()}))
    assert counts(service) == before
    assert service.exact(request.id) == original.stored
    with service.sessions.begin() as db:
        row = db.execute(select(*CoverageFragmentRow.__table__.c)).mappings().one()

    # Repository metadata must match canonical contents even if SQL constraints were bypassed.
    class FakeResult:
        def mappings(self):
            return self

        def one_or_none(self):
            return dict(row, source_revision=row["source_revision"] + 1)

    class FakeSession:
        def execute(self, *args):
            return FakeResult()

    with pytest.raises(DomainError, match="inconsistent"):
        CoverageFragmentRepository(FakeSession()).get(request.id)


def test_fragment_concurrent_idempotency_and_database_immutability(fragments):
    service, state = fragments
    if service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL locks and truncate trigger")
    request, barrier = incoming(state), Barrier(2)
    before = counts(service)

    def run():
        barrier.wait(timeout=5)
        return service.record(CONTEXT, request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        values = tuple(pool.map(lambda _: run(), range(2)))
    assert sorted(value.duplicate for value in values) == [False, True]
    assert values[0].stored == values[1].stored
    assert tuple(a - b for a, b in zip(counts(service), before, strict=True)) == (1, 0, 1, 1, 1)
    for statement in (
        update(CoverageFragmentRow).values(fingerprint="0" * 64),
        delete(CoverageFragmentRow),
        text("TRUNCATE usage_coverage_fragments"),
    ):
        with service.sessions() as db, pytest.raises(DBAPIError):
            db.execute(statement)
    with pytest.raises(RuntimeError, match="history prevents downgrade"):
        command.downgrade(Config("alembic.ini"), "0059")
    command.check(Config("alembic.ini"))
