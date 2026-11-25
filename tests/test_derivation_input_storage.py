from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.modules.lyra.derivation_input_schemas import DerivationInputMaintenanceContext
from aris.modules.lyra.derivation_input_service import DerivationInputMaintenance
from aris.modules.lyra.derivation_repo import UsageDerivationRepository
from aris.modules.lyra.derivation_schemas import UsageDerivationArtifact, canonical_derivation
from aris.modules.lyra.models import UsageDerivation
from aris.modules.lyra.retention_repo import RetentionRepository
from tests.test_usage_derivations import CONTEXT, admin_state, derivations, history_state

__all__ = ["admin_state", "history_state", "derivations"]
MAINTENANCE = DerivationInputMaintenanceContext(request_id="fixture-input-copy")


@pytest.fixture
def old_inputs(derivations, monkeypatch):
    service, request, state = derivations
    original = UsageDerivationRepository.append

    def previous_storage(repo, row):
        artifact = UsageDerivationArtifact.model_validate_json(row.canonical_result)
        row.input_in_result = False
        row.canonical_request = canonical_derivation(artifact.request)
        original(repo, row)

    with monkeypatch.context() as patch:
        patch.setattr(UsageDerivationRepository, "append", previous_storage)
        for value in (request, request.model_copy(update={"id": uuid4()})):
            service.record(CONTEXT, value)
    maintenance = DerivationInputMaintenance(state[1], clock=lambda: state[5]["now"])
    return service, request, state, maintenance


def flags(sessions):
    with sessions() as db:
        return dict(db.execute(select(UsageDerivation.id, UsageDerivation.input_in_result)).all())


def test_input_copy_exit_preserves_artifacts_receipts_and_exact_source_requests(old_inputs):
    service, request, state, maintenance = old_inputs
    sessions = state[1]
    selection = maintenance.prepare("node-a")
    assert selection.targets == maintenance.prepare("node-a").targets
    assert len(selection.targets) == 2
    assert maintenance.prepare("node-b") is None
    before = {target.id: service.exact(target.id) for target in selection.targets}
    with sessions() as db:
        raw = dict(db.execute(select(UsageDerivation.id, UsageDerivation.canonical_request)).all())
        bounds = RetentionRepository(db).derivation_source_bounds(
            "agent-a", "node-a", maximum_records=8, maximum_characters=16384
        )
    expected_bytes = sum(len(value.encode()) - 4 for value in raw.values())
    result = maintenance.compact(MAINTENANCE, selection)
    assert not result.duplicate and result.inputs_deduplicated == 2
    assert result.bytes_removed == expected_bytes > 0
    assert (
        maintenance.compact(MAINTENANCE, selection).model_copy(update={"duplicate": False})
        == result
    )
    assert maintenance.prepare("node-a") is None
    assert {target.id: service.exact(target.id) for target in selection.targets} == before
    replay = service.record(CONTEXT, request)
    assert replay == before[request.id].receipt
    with sessions() as db:
        repo = UsageDerivationRepository(db)
        assert repo.get_many(tuple(before)) == before
        restored = dict(db.execute(select(UsageDerivation.id, repo.request_expression())).all())
        assert restored == raw
        assert (
            RetentionRepository(db).derivation_source_bounds(
                "agent-a", "node-a", maximum_records=8, maximum_characters=16384
            )
            == bounds
        )
        assert all(db.scalars(select(UsageDerivation.input_in_result)))


def test_input_copy_exit_checks_binding_and_rolls_back_interrupted_commits(old_inputs):
    _, _, state, maintenance = old_inputs
    sessions, engine = state[1:3]
    selection = maintenance.prepare("node-a")
    modified = selection.model_copy(
        update={
            "targets": (
                selection.targets[0].model_copy(update={"result_fingerprint": "0" * 64}),
                *selection.targets[1:],
            )
        }
    )
    with pytest.raises(DomainError) as changed:
        maintenance.compact(MAINTENANCE, modified)
    assert changed.value.code == "CONFLICT" and not any(flags(sessions).values())

    def interrupted(_):
        raise RuntimeError("fixture before commit")

    event.listen(engine, "commit", interrupted)
    try:
        with pytest.raises(RuntimeError, match="fixture before commit"):
            maintenance.compact(MAINTENANCE, selection)
    finally:
        event.remove(engine, "commit", interrupted)
    assert not any(flags(sessions).values())
    with sessions() as db:
        assert db.get(AuditEntry, str(selection.id)) is None
    assert maintenance.compact(MAINTENANCE, selection).inputs_deduplicated == 2
    with pytest.raises(DomainError):
        maintenance.compact(MAINTENANCE, selection.model_copy(update={"node_id": "node-b"}))


def test_input_storage_migration_keeps_populated_old_rows_and_one_way_protection(old_inputs):
    service, _, state, maintenance = old_inputs
    cfg = Config("alembic.ini")
    before = flags(state[1])
    command.downgrade(cfg, "0056")
    command.upgrade(cfg, "head")
    command.check(cfg)
    assert flags(state[1]) == before
    selection = maintenance.prepare("node-a")
    maintenance.compact(MAINTENANCE, selection)
    command.downgrade(cfg, "0056")
    command.upgrade(cfg, "head")
    command.check(cfg)
    assert flags(state[1]) == before
    next_operation = maintenance.prepare("node-a")
    # A previous maintenance receipt remains valid only while its layout is retained.
    maintenance.compact(MAINTENANCE, next_operation)
    with state[1].begin() as db:
        with pytest.raises(DBAPIError), db.begin_nested():
            db.execute(update(UsageDerivation).values(canonical_result="{}"))
    with state[1].begin() as db:
        with pytest.raises(DBAPIError), db.begin_nested():
            db.execute(update(UsageDerivation).values(input_in_result=False))
    assert all(
        service.exact(row.id).receipt.request_fingerprint == row.request_fingerprint
        for row in selection.targets
    )


def test_postgresql_input_copy_dedup_has_one_winner_and_retains_truncate_guard(old_inputs):
    _, _, state, maintenance = old_inputs
    if state[2].dialect.name != "postgresql":
        pytest.skip("requires independent PostgreSQL row locking and trigger DDL")
    selected = maintenance.prepare("node-a")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: maintenance.compact(MAINTENANCE, selected), range(2)))
    assert sorted(value.duplicate for value in results) == [False, True]
    with state[1].begin() as db:
        with pytest.raises(DBAPIError), db.begin_nested():
            db.execute(text("TRUNCATE usage_derivations CASCADE"))
        assert db.scalar(select(func.count()).select_from(UsageDerivation)) == 2
