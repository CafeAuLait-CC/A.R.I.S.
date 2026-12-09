import json
import weakref
from collections import Counter
from contextlib import nullcontext

import pytest
from sqlalchemy import event, text, update

from aris.core.contracts import DomainError
from aris.modules.lyra import trace_metadata_scope as metadata
from aris.modules.lyra.trace_attestation_repo import TraceAttestationRepository
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.vega.models import AgentMessage
from tests.test_trace_attestations import attested, consumer, service

__all__ = ["attested", "consumer"]


def postgres_state(attested):
    state, receipts, attestations = attested
    if state.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL read-only repeatable metadata snapshots")
    return state, receipts, tuple(value.attestation for value in attestations)


def test_metadata_reuse_reduces_sql_and_decoding_without_skipping_originals(
    attested, monkeypatch, record_property
):
    state, _, attestations = postgres_state(attested)
    reader = service(state)
    engine = state.sessions.kw["bind"]
    counts = Counter()

    def executed(conn, cursor, statement, *args):
        for table in ("usage_trace_records", "usage_trace_attestations", "agent_messages"):
            if "FROM " + table in statement:
                counts[table] += 1

    original_record = UsageTraceRepository._record
    original_attestation = TraceAttestationRepository._decode
    original_page = reader.verifier.archive.page_in_transaction
    original_anchor = reader.verifier.observations.observation_in_transaction

    def decode_trace(row):
        counts["trace_decodes"] += 1
        return original_record(row)

    def decode_attestation(row):
        counts["attestation_decodes"] += 1
        return original_attestation(row)

    def page(*args, **kwargs):
        counts["original_pages"] += 1
        return original_page(*args, **kwargs)

    def anchor(*args, **kwargs):
        counts["original_anchors"] += 1
        return original_anchor(*args, **kwargs)

    monkeypatch.setattr(UsageTraceRepository, "_record", staticmethod(decode_trace))
    monkeypatch.setattr(TraceAttestationRepository, "_decode", staticmethod(decode_attestation))
    monkeypatch.setattr(reader.verifier.archive, "page_in_transaction", page)
    monkeypatch.setattr(reader.verifier.observations, "observation_in_transaction", anchor)

    def run(scoped):
        counts.clear()
        with state.sessions() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            with metadata.trace_metadata_scope(db) if scoped else nullcontext():
                for value in (*attestations, *attestations):
                    assert reader.reverify_in_transaction(db, value.request.id) == value
        return counts.copy()

    event.listen(engine, "before_cursor_execute", executed)
    try:
        baseline, reused = run(False), run(True)
        for key in (
            "usage_trace_records",
            "usage_trace_attestations",
            "trace_decodes",
            "attestation_decodes",
        ):
            assert 0 < reused[key] < baseline[key]
        for key in ("agent_messages", "original_pages", "original_anchors"):
            assert reused[key] == baseline[key] > 0
        with monkeypatch.context() as cap:
            cap.setattr(metadata, "MAX_TRACE_METADATA_ROWS", 1)
            limited = run(True)
        assert limited["usage_trace_records"] > reused["usage_trace_records"]
        with monkeypatch.context() as cap:
            cap.setattr(metadata, "MAX_TRACE_METADATA_BYTES", 0)
            unretained = run(True)
        for key in baseline:
            assert unretained[key] == baseline[key]
        for key in ("original_pages", "original_anchors"):
            assert limited[key] == baseline[key]
        record_property(
            "metadata_counts",
            json.dumps(
                {
                    "baseline": baseline,
                    "reused": reused,
                    "one_row": limited,
                    "zero_bytes": unretained,
                }
            ),
        )
    finally:
        event.remove(engine, "before_cursor_execute", executed)


def test_metadata_scope_releases_rows_on_end_exception_and_nested_failure(attested):
    state, receipts, attestations = postgres_state(attested)
    trace_id, attestation = receipts[-1].id, attestations[-1]
    with state.sessions() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        with metadata.trace_metadata_scope(db):
            traces, proofs = UsageTraceRepository(db), TraceAttestationRepository(db)
            record = traces.get(trace_id)
            proof = proofs.get(attestation.request.id)
            assert record is not None and proof is not None
            assert traces.progress(trace_id) is record
            assert proofs.get(trace_id, by_record=True) is proof
            record_ref, proof_ref = weakref.ref(record), weakref.ref(proof)
            del record, proof
            assert record_ref() is not None and proof_ref() is not None
            db.commit()
            assert record_ref() is None and proof_ref() is None
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            fresh = traces.get(trace_id)
            assert fresh is not None
            # The still-open Python context cannot attach its old cache to a new root.
            assert traces.get(trace_id) is not fresh
        with metadata.trace_metadata_scope(db):
            outer = traces.get(trace_id)
            with metadata.trace_metadata_scope(db):
                assert traces.get(trace_id) is not outer
            assert traces.get(trace_id) is outer
            with pytest.raises(RuntimeError, match="abort metadata group"):
                with metadata.trace_metadata_scope(db):
                    inner = traces.get(trace_id)
                    inner_ref = weakref.ref(inner)
                    del inner
                    raise RuntimeError("abort metadata group")
            assert inner_ref() is None
            assert traces.get(trace_id) is not outer
        db.rollback()
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ WRITE"))
        with pytest.raises(ValueError, match="read-only repeatable"):
            with metadata.trace_metadata_scope(db):
                pytest.fail("Read-write transaction reused metadata")


@pytest.mark.parametrize("seq", [3, 5])
def test_metadata_reuse_preserves_original_source_snapshot_and_new_root_rechecks(attested, seq):
    state, _, attestations = postgres_state(attested)
    reader, value = service(state), attestations[-1]
    engine = state.sessions.kw["bind"]
    with state.sessions() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        with metadata.trace_metadata_scope(db):
            assert reader.reverify_in_transaction(db, value.request.id) == value
            with engine.begin() as other:
                other.execute(
                    update(AgentMessage).where(AgentMessage.seq == seq).values(fingerprint="f" * 64)
                )
            # All source reads still use the same original repeatable snapshot.
            assert reader.reverify_in_transaction(db, value.request.id) == value
            db.rollback()
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            with pytest.raises(DomainError):
                reader.reverify_in_transaction(db, value.request.id)
