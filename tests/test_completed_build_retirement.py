from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from time import monotonic
from uuid import uuid4, uuid5

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError
from aris.modules.lyra.build_abandonment_schemas import (
    AbandonCoverageBuild,
    BuildAbandonmentContext,
)
from aris.modules.lyra.build_abandonment_service import (
    abandon_coverage_build_in_transaction,
    can_abandon_coverage_build_in_transaction,
)
from aris.modules.lyra.build_inventory_repo import BuildInventoryRepository
from aris.modules.lyra.build_lifecycle_repo import BuildLifecycleRepository
from aris.modules.lyra.build_seal_repo import BuildSealRepository
from aris.modules.lyra.build_seal_schemas import (
    BuildProofMaintenanceContext,
    CompletedBuildSeal,
    RetireBuildProofs,
    SealCompletedBuild,
    SealedBuildProof,
    pack_build_proofs,
    unpack_build_proofs,
)
from aris.modules.lyra.build_seal_service import CompletedBuildMaintenance
from aris.modules.lyra.coverage_build_repo import BUILD_READ_BATCH, CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import (
    MAX_BUILD_PLAN_BYTES,
    AdmitCoverageWindow,
    completed_coverage_window_id,
)
from aris.modules.lyra.models import CoverageBuildPlanRow
from aris.modules.lyra.reporting_status import reporting_day_progress
from aris.modules.lyra.retention_service import coverage_build_dependencies_in_transaction
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from tests.test_administration import NOW
from tests.test_coverage_builds import (
    acceptance,
    admin_state,
    build_request,
    build_service,
    counts,
    derivations,
    drain,
    history_state,
    ledger,
    next_step,
    open_reference,
    partition_recording,
    service_for,
    stable_recording,
)
from tests.test_usage_ledger import POST

__all__ = [
    "acceptance",
    "admin_state",
    "derivations",
    "history_state",
    "ledger",
    "partition_recording",
    "stable_recording",
]
CONTEXT = BuildProofMaintenanceContext(request_id="fixture-completed-proof-retirement")


def test_compact_completed_proof_codec_covers_nonzero_revisions_and_index_integrity():
    plan_id = uuid4()
    first = 1501
    proofs = tuple(
        SealedBuildProof(
            manifest_id=uuid5(plan_id, "coverage-source:" + str(revision)),
            step_fingerprint=f"{revision:064x}",
            manifest_fingerprint=f"{revision + 10000:064x}",
        )
        for revision in range(first, first + 4096)
    )
    packed = pack_build_proofs(proofs)
    assert len(packed) == 327680 and unpack_build_proofs(packed) == proofs
    value = CompletedBuildSeal.model_construct(
        plan_id=plan_id,
        snapshot_id=completed_coverage_window_id(plan_id),
        node_id="node-a",
        plan_fingerprint="a" * 64,
        snapshot_fingerprint="b" * 64,
        first_revision=first,
        proofs=proofs,
        last_step_at=NOW,
        sealed_at=NOW + timedelta(seconds=1),
        fingerprint="0" * 64,
    )
    data = {**value.model_dump(), "fingerprint": value.content_fingerprint()}
    assert CompletedBuildSeal.model_validate(data).through_revision == first + 4095
    for malformed in (b"", packed[:-1], packed + b"0" * 80):
        with pytest.raises(ValueError, match="size"):
            unpack_build_proofs(malformed)
    for changes in ({"proofs": proofs[::-1]}, {"plan_id": uuid4()}, {"first_revision": 1}):
        with pytest.raises(ValueError):
            CompletedBuildSeal.model_validate({**data, **changes})


def setup(stable):
    writer, closed, (app, _, _) = stable
    writer.accept_and_record(POST, open_reference(app, closed))
    build = build_service(service_for(writer))
    plan = build.create(POST, build_request(build))
    cutoff = (NOW + timedelta(days=7 - NOW.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    maintenance = CompletedBuildMaintenance(
        build.sessions, clock=lambda: max(cutoff + timedelta(days=8), build.clock())
    )
    return build, plan, maintenance, cutoff


def test_abandon_unfinished_build_releases_only_its_source_and_prevents_resumption(
    stable_recording,
):
    build, plan, _, cutoff = setup(stable_recording)
    build.advance(POST, next_step(plan, plan.start_revision))
    request = AbandonCoverageBuild(
        plan_id=plan.request.id,
        source=plan.source.query,
        query=plan.request.query,
        configuration_fingerprint=plan.configuration.fingerprint,
    )
    context = BuildAbandonmentContext(
        actor_id=uuid4(), command_id=uuid4(), request_id="fixture-abandon"
    )
    with build.sessions() as db:
        before = coverage_build_dependencies_in_transaction(db, plan.request.query.node_id)
    with build.sessions.begin() as db:
        receipt = abandon_coverage_build_in_transaction(db, context, request, now=cutoff)
        assert receipt.last_revision == plan.start_revision + 1
    with build.sessions() as db:
        after = coverage_build_dependencies_in_transaction(db, plan.request.query.node_id)
        assert after.reviewed_builds == before.reviewed_builds
        assert after.builds_without_saved_windows == before.builds_without_saved_windows - 1
        assert after.abandoned_builds == 1
    with build.sessions.begin() as db:
        assert abandon_coverage_build_in_transaction(db, context, request, now=cutoff) == receipt
    for action in (
        lambda: build.create(POST, plan.request),
        lambda: build.advance(POST, next_step(plan, receipt.last_revision)),
        lambda: build.finish(POST, plan.request.id),
    ):
        with pytest.raises(DomainError) as stopped:
            action()
        assert stopped.value.code == "COVERAGE_BUILD_ABANDONED"
    # A tombstone also covers work that failed before admission.
    fresh = request.model_copy(update={"plan_id": uuid4()})
    with build.sessions.begin() as db:
        absent = abandon_coverage_build_in_transaction(db, context, fresh, now=cutoff)
        assert absent.plan_fingerprint is None and absent.last_revision is None
    with pytest.raises(DomainError) as stopped:
        build.create(POST, plan.request.model_copy(update={"id": fresh.plan_id}))
    assert stopped.value.code == "COVERAGE_BUILD_ABANDONED"
    completed = build.create(POST, plan.request.model_copy(update={"id": uuid4()}))
    drain(build, completed)
    saved_request = request.model_copy(update={"plan_id": completed.request.id})
    with build.sessions() as db:
        assert not can_abandon_coverage_build_in_transaction(db, saved_request)
    with pytest.raises(DomainError, match="saved day"), build.sessions.begin() as db:
        abandon_coverage_build_in_transaction(db, context, saved_request, now=cutoff)
    for sql in (
        "DELETE FROM usage_coverage_build_lifecycle",
        "UPDATE usage_coverage_build_lifecycle SET state='active',canonical_abandonment=NULL",
    ):
        with pytest.raises(DBAPIError), build.sessions.begin() as db:
            db.execute(text(sql))


def test_abandonment_fence_rejects_an_old_repeatable_read_snapshot(stable_recording):
    build, plan, _, cutoff = setup(stable_recording)
    with build.sessions() as stale:
        if stale.get_bind().dialect.name != "postgresql":
            pytest.skip("native repeatable-read admission fence")
        stale.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        assert BuildLifecycleRepository(stale).abandoned(plan.request.id) is None
        with build.sessions.begin() as current:
            abandon_coverage_build_in_transaction(
                current,
                BuildAbandonmentContext(
                    actor_id=uuid4(), command_id=uuid4(), request_id="fixture-stale-admission"
                ),
                AbandonCoverageBuild(
                    plan_id=plan.request.id,
                    source=plan.source.query,
                    query=plan.request.query,
                    configuration_fingerprint=plan.configuration.fingerprint,
                ),
                now=cutoff,
            )
        with pytest.raises(DBAPIError) as changed:
            BuildLifecycleRepository(stale).require_active(plan.request.id, locked=True)
        assert changed.value.orig.sqlstate == "40001"


def seal_request(plan, snapshot, cutoff):
    return SealCompletedBuild(
        plan_id=plan.request.id,
        expected_snapshot_fingerprint=snapshot.fingerprint,
        before=cutoff,
        timezone="UTC",
    )


def batch(seal, *, first=None, last=None):
    return RetireBuildProofs(
        id=uuid4(),
        plan_id=seal.plan_id,
        expected_seal_fingerprint=seal.fingerprint,
        first_revision=seal.first_revision if first is None else first,
        through_revision=seal.through_revision if last is None else last,
    )


def test_retention_batches_builds_and_keeps_sealed_and_missing_sources_distinct(
    stable_recording, monkeypatch
):
    build, plan, maintenance, cutoff = setup(stable_recording)
    saved = drain(build, plan).snapshot
    seal = maintenance.seal(CONTEXT, seal_request(plan, saved, cutoff))
    for _ in range(BUILD_READ_BATCH):
        build.create(POST, plan.request.model_copy(update={"id": uuid4()}))

    def inspect():
        with build.sessions() as db:
            return recording_source_requirements_in_transaction(
                db, plan.source.query, deadline=monotonic() + 5
            )

    full_reads = []
    retained = UsageWindowRepository.retained

    def record_full_read(repo, id):
        full_reads.append(id)
        return retained(repo, id)

    monkeypatch.setattr(UsageWindowRepository, "retained", record_full_read)
    statements = []
    engine = build.sessions.kw["bind"]

    def collect(conn, cursor, statement, *args):
        statements.append(" ".join(statement.lower().split()))

    event.listen(engine, "before_cursor_execute", collect)
    try:
        result = inspect()
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert result.inspected_builds == BUILD_READ_BATCH + 1
    assert result.sealed_builds == 1 and result.earliest_required_seq is not None
    for table, key in (("coverage_build_plans", "id"), ("completed_build_seals", "plan_id")):
        selection = f"from usage_{table} where usage_{table}.{key} in ("
        assert sum(selection in sql for sql in statements) == 2

    assert plan.window_id not in full_reads
    assert len(full_reads) == BUILD_READ_BATCH
    assert sum("json_extract" in sql and "usage_window_snapshots" in sql for sql in statements) == 1
    statements.clear()
    event.listen(engine, "before_cursor_execute", collect)
    try:
        assert inspect() == result and plan.window_id not in full_reads
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert not any("json_extract" in sql and "usage_window_snapshots" in sql for sql in statements)
    with build.sessions() as db:
        repo = BuildInventoryRepository(db)
        binding = repo.live_sealed_bindings((plan.window_id,))[plan.window_id]
        assert binding.matches(plan, seal)
        assert not replace(binding, request_hash="0" * 64).matches(plan, seal)
        assert not replace(binding, index=replace(binding.index, node_id="another-node")).matches(
            plan, seal
        )
        assert not replace(
            binding, index=replace(binding.index, start_at=binding.index.end_at)
        ).matches(plan, seal)
        with pytest.raises(ValueError, match="distinct"):
            repo.live_sealed_bindings((plan.window_id, plan.window_id))
    with monkeypatch.context() as no_positive:
        no_positive.setattr(BuildInventoryRepository, "live_sealed_bindings", lambda *_: {})
        assert inspect() == result and plan.window_id in full_reads

    original = CoverageBuildRepository.get_many
    with monkeypatch.context() as missing:

        def without_bound_plan(repo, ids):
            plans = original(repo, ids)
            plans.pop(plan.request.id, None)
            return plans

        missing.setattr(CoverageBuildRepository, "get_many", without_bound_plan)
        with pytest.raises(DomainError, match="Coverage build source differs"):
            inspect()
    with monkeypatch.context() as mismatch:

        def wrong_binding(repo, ids):
            for id in ids:
                yield (
                    seal.model_copy(update={"plan_fingerprint": "0" * 64})
                    if id == seal.plan_id
                    else None
                )

        mismatch.setattr(BuildSealRepository, "for_plans", wrong_binding)
        with pytest.raises(DomainError, match="seal is inconsistent"):
            inspect()

    with monkeypatch.context() as wrong_manifest:
        wrong = seal.proofs[0].model_copy(update={"manifest_fingerprint": "0" * 64})
        forged = seal.model_copy(update={"proofs": (wrong, *seal.proofs[1:])})
        wrong_manifest.setattr(
            BuildSealRepository,
            "for_plans",
            lambda repo, ids: (forged if id == seal.plan_id else None for id in ids),
        )
        with pytest.raises(DomainError, match="seal is inconsistent"):
            inspect()

    def oversized(mapper, conn, row):
        row.canonical_plan += " " * MAX_BUILD_PLAN_BYTES

    event.listen(CoverageBuildPlanRow, "before_insert", oversized)
    try:
        bad = build.create(POST, plan.request.model_copy(update={"id": uuid4()}))
    finally:
        event.remove(CoverageBuildPlanRow, "before_insert", oversized)
    with build.sessions() as db:
        with pytest.raises(DomainError, match="coverage build is inconsistent"):
            CoverageBuildRepository(db).get_many((plan.request.id, bad.request.id))


def test_completed_proof_exit_keeps_fixed_result_progress_and_later_build(stable_recording):
    build, plan, maintenance, cutoff = setup(stable_recording)
    with pytest.raises(DomainError, match="Save the completed"):
        maintenance.seal(
            CONTEXT,
            SealCompletedBuild(
                plan_id=plan.request.id,
                expected_snapshot_fingerprint="a" * 64,
                before=cutoff,
                timezone="UTC",
            ),
        )
    saved = drain(build, plan).snapshot
    request = seal_request(plan, saved, cutoff)
    assert maintenance.inspect(request).state == "needs_seal"
    with pytest.raises(DomainError, match="scope"):
        maintenance.seal(
            CONTEXT, request.model_copy(update={"expected_snapshot_fingerprint": "a" * 64})
        )
    seal = maintenance.seal(CONTEXT, request)
    pending = maintenance.inspect(request)
    assert pending.state == "pending" and pending == maintenance.inspect(request)
    assert len(seal.proofs) >= 2 and maintenance.seal(CONTEXT, request) == seal
    with build.sessions() as db:
        assert BuildSealRepository(db).snapshot_references(seal.node_id, (seal.snapshot_id,)) == {
            seal.snapshot_id
        }
        assert (
            BuildSealRepository(db).snapshot_references("another-node", (seal.snapshot_id,))
            == set()
        )
    original = counts(build)
    first = batch(seal, last=seal.first_revision)
    assert not maintenance.retire(CONTEXT, first).duplicate
    assert maintenance.retire(CONTEXT, first).duplicate
    remaining = batch(seal, first=seal.first_revision + 1)
    maintenance.retire(CONTEXT, remaining)
    assert counts(build)[1:3] == (0, 0)
    assert maintenance.inspect(request).state == "complete"
    assert counts(build)[3:6] == original[3:6]
    assert build.windows.exact(plan.window_id) == saved
    assert build.finish(POST, plan.request.id).duplicate
    progress = build.progress(plan.request.id)
    assert progress.sources_built and progress.window_saved
    assert progress.completed_steps == len(seal.proofs)
    assert progress.last_step_at == seal.last_step_at
    with build.sessions() as db:
        daily_progress = reporting_day_progress(
            db,
            plan.request.id,
            plan.request.query,
            plan.configuration.fingerprint,
            read_at=seal.sealed_at,
        )
        assert daily_progress.completed_steps == daily_progress.total_steps == len(seal.proofs)
    with build.sessions() as db:
        assert (
            build.completed_in_transaction(
                db,
                AdmitCoverageWindow(
                    id=plan.request.id,
                    query=plan.request.query,
                    expected_configuration_fingerprint=plan.configuration.fingerprint,
                ),
            )
            == saved
        )
    for action in (
        lambda: build.advance(POST, next_step(plan, plan.start_revision)),
        lambda: build.windows.reverify(plan.window_id),
    ):
        with pytest.raises(DomainError) as failure:
            action()
        assert failure.value.code == "COVERAGE_PROOFS_EXPIRED"
    successor = build.create(POST, build_request(build))
    rebuilt = drain(build, successor).snapshot
    assert rebuilt.window.verified_usage_microseconds == saved.window.verified_usage_microseconds
    assert rebuilt.window.total_usage_microseconds == saved.window.total_usage_microseconds


def test_working_proof_exit_is_atomic_and_unknown_references_still_block(stable_recording):
    build, plan, maintenance, cutoff = setup(stable_recording)
    saved = drain(build, plan).snapshot
    seal = maintenance.seal(CONTEXT, seal_request(plan, saved, cutoff))
    incoming = batch(seal)
    before = counts(build)
    engine = build.sessions.kw["bind"]

    def interrupt(conn, cursor, statement, *args):
        if statement.lower().startswith("delete from usage_coverage_manifests"):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Injected proof interruption", 503)

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(DomainError, match="Injected"):
            maintenance.retire(CONTEXT, incoming)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert counts(build) == before
    with build.sessions.begin() as db:
        db.execute(
            text(
                "CREATE TABLE fixture_retention_ref (id varchar(36) PRIMARY KEY "
                "REFERENCES usage_coverage_manifests(id))"
            )
        )
        db.execute(
            text("INSERT INTO fixture_retention_ref(id) VALUES(:id)"),
            {"id": str(seal.proofs[0].manifest_id)},
        )
    with pytest.raises(DomainError) as failure:
        maintenance.retire(CONTEXT, incoming)
    assert failure.value.code == "CONFLICT" and counts(build) == before
    with build.sessions.begin() as db:
        db.execute(text("DROP TABLE fixture_retention_ref"))
    with build.sessions() as db:
        for sql in (
            "UPDATE usage_coverage_manifests SET fingerprint=fingerprint",
            "DELETE FROM usage_coverage_build_plans",
            "DELETE FROM usage_completed_build_seals",
        ):
            with pytest.raises(DBAPIError, match="immutable"):
                db.execute(text(sql))
            db.rollback()
    assert maintenance.retire(CONTEXT, incoming).retired_steps == len(seal.proofs)
    assert build.windows.exact(plan.window_id) == saved


def test_postgresql_completed_proof_seal_migration_and_same_batch_race(
    stable_recording, settings, monkeypatch
):
    writer = stable_recording[0]
    if writer.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires real completed-build locks and PostgreSQL trigger DDL")
    monkeypatch.setenv("ARIS_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("ARIS_ENVIRONMENT", "test")
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "0054")
    command.upgrade(cfg, "head")
    command.check(cfg)
    build, plan, maintenance, cutoff = setup(stable_recording)
    saved = drain(build, plan).snapshot
    seal = maintenance.seal(CONTEXT, seal_request(plan, saved, cutoff))
    incoming = batch(seal)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(maintenance.retire, CONTEXT, incoming) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert sorted(row.duplicate for row in results) == [False, True]
    with pytest.raises(RuntimeError, match="Cannot discard completed"):
        command.downgrade(cfg, "0054")
    command.check(cfg)
