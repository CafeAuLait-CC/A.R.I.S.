"""Recover original entries without deriving new measurements from old summary totals."""

import json
import sys
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select

from aris.apps.ops import storage
from aris.core.contracts import DomainError
from aris.modules.lyra.derivation_provenance import derivation_provenance_fingerprint
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.ledger_entry_provenance import (
    assess_entry_index_reuse,
    original_entry_from_index,
)
from aris.modules.lyra.ledger_entry_reuse_repo import LedgerEntryReuseRepository
from aris.modules.lyra.ledger_entry_reuse_schemas import InspectLedgerEntryReuse
from aris.modules.lyra.ledger_entry_reuse_service import LedgerEntryReuseReader
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import canonical_ledger
from aris.modules.lyra.ledger_segment_repo import LedgerSegmentRepository
from aris.modules.lyra.ledger_segment_schemas import (
    CaptureLedgerSegment,
    ledger_entry_index,
    ledger_read_configuration,
)
from aris.modules.lyra.ledger_segment_service import LedgerSegmentService
from aris.modules.lyra.trace_consumer_schemas import UsageTraceConsumeContext
from tests.test_derivation_retirement import (
    admin_state,
    derivations,
    fixed_source_cutoffs,
    history_state,
    ledger,
    on_time_weekly_recording,
    partition_recording,
    prepared,
    source_weekly_recording,
    verified_week,
)

__all__ = [
    "admin_state",
    "derivations",
    "fixed_source_cutoffs",
    "history_state",
    "ledger",
    "on_time_weekly_recording",
    "partition_recording",
    "source_weekly_recording",
    "verified_week",
]


def test_original_measurement_reuse_requires_exact_entry_hash_and_original_sources(
    verified_week, monkeypatch, capsys
):
    schedules, _, _, _, _, maintenance = prepared(verified_week)
    assert maintenance.discover() == 1
    assert maintenance.run_once()["retired"] > 0
    with schedules.sessions() as db:
        node = db.scalar(select(DerivationRetirementRow.node_id).limit(1))
        head = UsageLedgerRepository(db).head(node)
    config = ledger_read_configuration(node)
    LedgerSegmentService(schedules.sessions, configuration=config, clock=schedules.clock).capture(
        UsageTraceConsumeContext(request_id="entry-reuse-proof"),
        CaptureLedgerSegment(
            id=uuid4(), target=head, expected_configuration_fingerprint=config.fingerprint
        ),
    )
    with schedules.sessions() as db:
        ids = tuple(UUID(id) for id in db.scalars(select(DerivationRetirementRow.derivation_id)))
        caps = DerivationRetirementRepository(db).get_many(ids)
        entries = UsageLedgerRepository(db).entries(
            tuple(cap.recording.ledger.entries[0] for cap in caps.values())
        )
        assert len(entries) == len(caps) > 1
        for cap in caps.values():
            original = entries[cap.recording.ledger.entries[0]]
            segment = LedgerSegmentRepository(db).covering(original.node_id, original.revision)
            assert segment is not None
            point = next(item for item in segment.entries if item.entry_id == original.id)
            assert cap.recording.ledger.created_at > point.recorded_at
            with pytest.raises(ValueError, match="Index differs"):
                original_entry_from_index(
                    point.model_copy(
                        update={
                            "recorded_at": cap.recording.ledger.created_at
                            + timedelta(microseconds=1)
                        }
                    ),
                    cap,
                    original.details.configuration,
                    event_id=original.event_id,
                    request_id=original.request_id,
                )
            for include_context in (True, False):
                # Old segment encodings omit posting context; exact old entry
                # hash still binds the shared configuration and request metadata.
                indexed = ledger_entry_index(original, include_posting_context=include_context)
                if include_context:
                    assert indexed == point
                recovered = original_entry_from_index(
                    indexed,
                    cap,
                    original.details.configuration,
                    event_id=original.event_id,
                    request_id=original.request_id,
                )
                assert canonical_ledger(recovered) == canonical_ledger(original)
                result = assess_entry_index_reuse(original, indexed, cap)
                assert result.original_entry_fingerprint == original.fingerprint
                assert result.original_body_bytes == len(canonical_ledger(original).encode())
                assert not result.deletion_enabled and not result.retirement_eligibility_assessed
            with pytest.raises(ValueError, match="fingerprint"):
                original_entry_from_index(
                    point,
                    cap,
                    original.details.configuration,
                    event_id=uuid4(),
                    request_id=original.request_id,
                )
            with pytest.raises(ValueError, match="fingerprint"):
                original_entry_from_index(
                    point,
                    cap,
                    original.details.configuration,
                    event_id=original.event_id,
                    request_id="changed-request",
                )
            for bad_point in (
                point.model_copy(update={"owner_id": uuid4()}),
                point.model_copy(update={"model": "another-model"}),
                point.model_copy(update={"source_derivation_id": uuid4()}),
                point.model_copy(update={"posting_configuration_fingerprint": "f" * 64}),
            ):
                with pytest.raises(ValueError):
                    original_entry_from_index(
                        bad_point,
                        cap,
                        original.details.configuration,
                        event_id=original.event_id,
                        request_id=original.request_id,
                    )
            with pytest.raises(ValueError):
                original_entry_from_index(
                    point,
                    cap.model_copy(update={"fingerprint": "f" * 64}),
                    original.details.configuration,
                    event_id=original.event_id,
                    request_id=original.request_id,
                )
            changed_source = cap.provenance.model_copy(
                update={"identity_revision": cap.provenance.identity_revision + 1}
            )
            changed_source = changed_source.model_copy(
                update={"fingerprint": derivation_provenance_fingerprint(changed_source)}
            )
            changed_cap = cap.model_copy(update={"provenance": changed_source})
            changed_cap = changed_cap.model_copy(
                update={"fingerprint": changed_cap.content_fingerprint()}
            )
            # Even a self-consistent replacement source cannot change the entry
            # authenticated by its already committed original fingerprint.
            with pytest.raises(ValueError, match="fingerprint"):
                assess_entry_index_reuse(original, point, changed_cap)
            different = next(other for other in caps.values() if other.id != cap.id)
            with pytest.raises(ValueError):
                assess_entry_index_reuse(original, point, different)
            with pytest.raises(ValueError):
                original_entry_from_index(
                    point,
                    cap,
                    original.details.configuration.model_copy(update={"source_ref": "changed"}),
                    event_id=original.event_id,
                    request_id=original.request_id,
                )
    # One already-built synthetic week also verifies bounded read-only paging
    # and the actual CLI path, rather than building a new database per assertion.
    reader = LedgerEntryReuseReader(schedules.sessions, clock=schedules.clock)
    engine = schedules.sessions.kw["bind"]
    statements = []

    def capture(connection, cursor, statement, *args):
        statements.append(statement.lower().strip())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        cursor, collected = None, []
        for _ in range(16):
            page = reader.inspect(
                InspectLedgerEntryReuse(node_id=node, limit=1, after_revision=cursor)
            )
            assert page.read_only and not page.deletion_enabled
            assert page.original_body_bytes == sum(
                item.original_body_bytes for item in page.entries
            )
            assert all(not item.retirement_eligibility_assessed for item in page.entries)
            collected.extend(item.entry_id for item in page.entries)
            cursor = page.next_revision
            if cursor is None:
                break
        else:
            pytest.fail("Bounded entry diagnostic pages did not finish")
        assert len(collected) == len(set(collected)) == len(caps)
        empty = reader.inspect(InspectLedgerEntryReuse(node_id="another-node"))
        assert not empty.entries and empty.next_revision is None and empty.original_body_bytes == 0
        encoded = page.model_dump_json()
        assert all(
            field not in encoded
            for field in ("owner_id", "gpu_uuid", "request_id", "canonical_entry", '"measurement":')
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert not any(
        sql.startswith(("insert", "update", "delete", "alter", "create", "drop"))
        for sql in statements
    )
    assert not any("from agent_messages" in sql for sql in statements)
    with monkeypatch.context() as patch:
        patch.setattr(DerivationRetirementRepository, "get_many", lambda *args: {})
        with pytest.raises(DomainError) as missing:
            reader.inspect(InspectLedgerEntryReuse(node_id=node))
        assert missing.value.status == 503
    with monkeypatch.context() as patch:
        patch.setattr(LedgerSegmentRepository, "covering_many", lambda *args, **kwargs: ())
        with pytest.raises(DomainError) as missing:
            reader.inspect(InspectLedgerEntryReuse(node_id=node))
        assert missing.value.status == 503
    with monkeypatch.context() as patch:
        actual = LedgerEntryReuseRepository.candidates

        def oversized(repo, query):
            return tuple(replace(item, source_bytes=262145) for item in actual(repo, query))

        patch.setattr(LedgerEntryReuseRepository, "candidates", oversized)
        with pytest.raises(DomainError) as size:
            reader.inspect(InspectLedgerEntryReuse(node_id=node))
        assert size.value.code == "USAGE_SOURCE_TOO_LARGE"
    with monkeypatch.context() as patch:
        patch.setattr(storage, "Settings", lambda: SimpleNamespace(database_url="synthetic-only"))
        patch.setattr(storage, "build_engine", lambda url: engine)
        patch.setattr(storage, "check_database", lambda *args: None)
        patch.setattr(
            sys, "argv", ["aris-storage", "--ledger-entry-reuse", node, "--ledger-entry-limit", "1"]
        )
        storage.run()
        output = json.loads(capsys.readouterr().out)
        assert output["read_only"] and not output["deletion_enabled"]
        assert len(output["entries"]) == 1 and output["next_revision"] is not None
