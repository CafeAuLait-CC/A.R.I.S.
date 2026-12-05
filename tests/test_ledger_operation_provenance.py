"""An existing success can supply exact operation content but cannot permit its deletion."""

import json
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select

from aris.apps.ops import storage
from aris.core.contracts import DomainError
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.ledger_operation_provenance import (
    assess_operation_receipt_reuse,
    original_operation_from_retirement,
)
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_reuse_repo import LedgerReuseCandidate, LedgerReuseRepository
from aris.modules.lyra.ledger_reuse_schemas import InspectLedgerOperationReuse
from aris.modules.lyra.ledger_reuse_service import LedgerOperationReuseReader
from aris.modules.lyra.ledger_schemas import canonical_ledger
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


def test_original_operation_reuse_is_exact_bounded_and_never_a_deletion_permit(
    verified_week, monkeypatch, capsys
):
    schedules, _, _, _, _, maintenance = prepared(verified_week)
    assert maintenance.discover() == 1
    assert maintenance.run_once()["retired"] > 0
    with schedules.sessions() as db:
        ids = tuple(UUID(id) for id in db.scalars(select(DerivationRetirementRow.derivation_id)))
        cap = DerivationRetirementRepository(db).get(ids[0])
        operation = UsageLedgerRepository(db).operation(cap.recording.id, duplicate=False)
    original = canonical_ledger(operation)
    restored = original_operation_from_retirement(cap)
    assert canonical_ledger(restored) == original
    result = assess_operation_receipt_reuse(operation, cap)
    assert result.operation_id == operation.request.id and result.derivation_retirement_id == cap.id
    assert not result.retirement_eligibility_assessed and not result.deletion_enabled
    assert not result.quota_usage_available
    assert result.original_request_bytes == len(canonical_ledger(operation.request).encode())
    assert result.original_result_bytes == len(canonical_ledger(operation.receipt).encode())
    assert (
        "entries" not in result.model_dump_json()
        and "source_session_index" not in result.model_dump_json()
    )
    # Replays may mark the returned result duplicate; this candidate deliberately
    # compares the original immutable success, never normalizes an arbitrary replay.
    replay = operation.model_copy(
        update={"receipt": operation.receipt.model_copy(update={"duplicate": True})}
    )
    with pytest.raises(ValueError, match="differs"):
        assess_operation_receipt_reuse(replay, cap)
    with pytest.raises(ValidationError):
        original_operation_from_retirement(cap.model_copy(update={"fingerprint": "f" * 64}))
    with pytest.raises(ValidationError):
        original_operation_from_retirement(
            cap.model_copy(
                update={
                    "recording": cap.recording.model_copy(
                        update={"session_index": cap.recording.session_index + 1}
                    )
                }
            )
        )
    with pytest.raises(ValidationError):
        assess_operation_receipt_reuse(
            operation.model_copy(
                update={"request": operation.request.model_copy(update={"id": uuid4()})}
            ),
            cap,
        )
    with pytest.raises(ValidationError):
        type(result).model_validate({**result.model_dump(), "deletion_enabled": True})
    assert canonical_ledger(operation) == original
    reader = LedgerOperationReuseReader(schedules.sessions, clock=schedules.clock)
    engine = schedules.sessions.kw["bind"]
    statements = []

    def capture(connection, cursor, statement, *args):
        statements.append(statement.lower().strip())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        cursor, collected = None, []
        for _ in range(32):
            page = reader.inspect(
                InspectLedgerOperationReuse(node_id=cap.provenance.node_id, limit=1, after=cursor)
            )
            assert page.read_only and not page.deletion_enabled
            collected.extend(item.operation_id for item in page.operations)
            assert page.original_body_bytes == sum(
                item.original_request_bytes + item.original_result_bytes for item in page.operations
            )
            cursor = page.next
            if cursor is None:
                break
        else:
            pytest.fail("Bounded diagnostic pages did not finish")
        assert len(set(collected)) == len(collected) == len(ids)
        empty = reader.inspect(InspectLedgerOperationReuse(node_id="another-node"))
        assert not empty.operations and empty.next is None and empty.original_body_bytes == 0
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
            reader.inspect(InspectLedgerOperationReuse(node_id=cap.provenance.node_id))
        assert missing.value.code == "DEPENDENCY_UNAVAILABLE"
    with monkeypatch.context() as patch:
        patch.setattr(
            LedgerReuseRepository,
            "candidates",
            lambda *args: (
                LedgerReuseCandidate(
                    cap.provenance.id, cap.recording.id, cap.provenance.as_of, 262145
                ),
            ),
        )
        with pytest.raises(DomainError) as excessive:
            reader.inspect(InspectLedgerOperationReuse(node_id=cap.provenance.node_id))
        assert excessive.value.code == "USAGE_SOURCE_TOO_LARGE"
    with monkeypatch.context() as patch:
        disposed = []
        patch.setattr(storage, "Settings", lambda: SimpleNamespace(database_url="synthetic-only"))
        patch.setattr(
            storage,
            "build_engine",
            lambda _: SimpleNamespace(dispose=lambda: disposed.append(True)),
        )
        patch.setattr(storage, "session_factory", lambda _: schedules.sessions)
        patch.setattr(storage, "check_database", lambda _: None)
        patch.setattr(
            sys,
            "argv",
            [
                "aris-storage",
                "--ledger-operation-reuse",
                cap.provenance.node_id,
                "--ledger-operation-limit",
                "1",
            ],
        )
        storage.run()
        payload = json.loads(capsys.readouterr().out)
        assert (
            payload["read_only"]
            and not payload["deletion_enabled"]
            and len(payload["operations"]) == 1
        )
        assert disposed == [True] and "owner_id" not in json.dumps(payload)


def test_ledger_reuse_cli_rejects_invalid_scope_before_loading_configuration(monkeypatch, capsys):
    def no_configuration():
        pytest.fail("Invalid or help-only arguments must not read database credentials")

    monkeypatch.setattr(storage, "Settings", no_configuration)
    for arguments in (
        ["--ledger-operation-reuse", ""],
        ["--ledger-operation-limit", "1"],
        ["--ledger-operation-reuse", "node-a", "--ledger-operation-limit", "0"],
        ["--ledger-operation-reuse", "node-a", "--ledger-operation-limit", "17"],
        ["--ledger-operation-reuse", "node-a", "--pending-types"],
        ["--ledger-entry-reuse", ""],
        ["--ledger-entry-limit", "1"],
        ["--ledger-entry-after", "1"],
        ["--ledger-entry-reuse", "node-a", "--ledger-entry-limit", "0"],
        ["--ledger-entry-reuse", "node-a", "--ledger-entry-limit", "17"],
        ["--ledger-entry-reuse", "node-a", "--ledger-entry-after", "0"],
        ["--ledger-entry-reuse", "node-a", "--pending-types"],
        ["--ledger-entry-reuse", "node-a", "--ledger-operation-reuse", "node-a"],
        [
            "--ledger-operation-reuse",
            "node-a",
            "--ledger-operation-after",
            "2026-12-04",
            str(uuid4()),
        ],
    ):
        monkeypatch.setattr(sys, "argv", ["aris-storage", *arguments])
        with pytest.raises(SystemExit) as invalid:
            storage.run()
        assert invalid.value.code == 2
        assert "error:" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", ["aris-storage", "--help"])
    with pytest.raises(SystemExit) as help_exit:
        storage.run()
    assert help_exit.value.code == 0 and "--ledger-operation-reuse" in capsys.readouterr().out
