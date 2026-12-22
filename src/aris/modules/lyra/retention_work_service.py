"""Bounded original-source requirements of work that can still execute."""

from collections.abc import Iterator
from itertools import batched
from time import monotonic

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.build_abandonment_service import checked_abandoned_build_in_transaction
from aris.modules.lyra.build_inventory_repo import BuildInventoryRepository, LiveBuildBinding
from aris.modules.lyra.build_lifecycle_repo import BuildLifecycleRepository
from aris.modules.lyra.build_seal_repo import BuildSealRepository, check_seal_binding
from aris.modules.lyra.build_seal_schemas import CompletedBuildSeal
from aris.modules.lyra.coverage_build_repo import BUILD_READ_BATCH, CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import StoredCoverageBuild
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_sources import stream_source_floor
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.day_provenance import DaySnapshotProvenance
from aris.modules.lyra.method_closure_repo import AccountingClosureRepository
from aris.modules.lyra.recording_job_repo import RecordingJobRepository
from aris.modules.lyra.recording_plan_repo import RecordingPlanRepository
from aris.modules.lyra.residency_state import ResidencyRun
from aris.modules.lyra.retention_capture_service import observed_replay_floor
from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.lyra.retention_service import MAX_REVIEWED_BUILDS, _earliest_replay_source
from aris.modules.lyra.run_recording_schemas import ClosedRunRecordingRequest
from aris.modules.lyra.sampling_history_repo import SamplingHistoryRepository
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.stable_dispatch_repo import StableDispatchRepository
from aris.modules.lyra.stable_window_acceptance_repo import StableWindowAcceptanceRepository
from aris.modules.lyra.stable_window_plan_repo import StableWindowPlanRepository
from aris.modules.lyra.stable_window_plan_schemas import MAX_STABLE_PLAN_BYTES
from aris.modules.lyra.stable_window_recording_schemas import StableWindowJobRequest
from aris.modules.lyra.terminal_layouts import terminal_insufficient_layout
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery

MAX_PENDING_WORK = 64
MAX_REVIEWED_STABLE_PLANS = 512
MAX_REVIEWED_STABLE_BYTES = MAX_PENDING_WORK * MAX_STABLE_PLAN_BYTES


class RecordingSourceRequirements(IntervalContract):
    source: UsageArchiveHeadQuery
    inspected_jobs: int
    inspected_partition_plans: int
    inspected_stable_plans: int
    inspected_acceptances: int
    inspected_builds: int
    sealed_builds: int
    empty_completed_builds: int
    abandoned_builds: int = 0
    superseded_streams: int = 0
    earliest_required_seq: int | None


def recording_source_requirements_in_transaction(
    db: Session, source: UsageArchiveHeadQuery, *, deadline: float
) -> RecordingSourceRequirements:
    def check_deadline() -> None:
        if monotonic() >= deadline:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Pending source inventory timed out", 503)

    check_deadline()
    repo = RetentionRepository(db)
    jobs, partitions, stable, acceptances = repo.pending_work_ids(
        MAX_PENDING_WORK + 1, stable_limit=MAX_REVIEWED_STABLE_PLANS + 1
    )
    if len(stable) > MAX_REVIEWED_STABLE_PLANS or any(
        len(items) > MAX_PENDING_WORK for items in (jobs, partitions, acceptances)
    ):
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Pending source inventory exceeds its budget", 503
        )
    earliest: int | None = None

    def consider(agent: str, node: str, seq: int) -> None:
        nonlocal earliest
        if seq < 1:
            raise DomainError("CONFLICT", "Pending work has an invalid source", 409)
        if (agent, node) == (source.agent_id, source.node_id):
            earliest = min(earliest, seq) if earliest is not None else seq
        if monotonic() >= deadline:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Pending source inventory timed out", 503)

    def run(value: ResidencyRun) -> None:
        consider(value.first.agent_id, value.first.node_id, value.first.seq)

    sampling = SamplingHistoryRepository(db).position(source)
    if sampling is not None:
        consider(source.agent_id, source.node_id, sampling.through_seq + 1)

    streams = repo.pending_coverage_stream_ids(source.node_id, MAX_PENDING_WORK + 1)
    if len(streams) > MAX_PENDING_WORK:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Pending coverage streams exceed their budget", 503
        )
    superseded_streams = 0
    closures = AccountingClosureRepository(db)
    for id in streams:
        stream = CoverageStreamRepository(db).get(id)
        if stream is None:
            raise DomainError("CONFLICT", "Pending coverage stream disappeared", 409)
        config = stream.plan.configuration.trace
        closure = closures.get(config.consumer_id)
        if closure is not None:
            if closure.superseded_stream != stream:
                raise DomainError("CONFLICT", "Sealed accounting journal differs", 409)
            closures.require_position(closure, UsageTraceRepository(db).position(config))
            closures.require_successor_position(
                closure, UsageTraceRepository(db).position(closure.successor.trace)
            )
            superseded_streams += 1
            continue
        consider(
            config.agent_id, config.node_id, stream_source_floor(db, config, stream.position.source)
        )

    for id in jobs:
        job = RecordingJobRepository(db).get(id)
        if job is None:
            raise DomainError("CONFLICT", "Pending recording job disappeared", 409)
        request = job.request
        if isinstance(request, StableWindowJobRequest):
            accepted = StableWindowAcceptanceRepository(db).get(request.key)
            if accepted is None or request != StableWindowJobRequest.from_acceptance(accepted):
                raise DomainError(
                    "CONFLICT", "Pending stable job differs from accepted evidence", 409
                )
            original = accepted.proof.original
            point = original.parent_run.first
            consider(point.agent_id, point.node_id, observed_replay_floor(db, original))
        else:
            reference = (
                request.reference
                if isinstance(request, ClosedRunRecordingRequest)
                else request.partition.reference
            )
            record = UsageTraceRepository(db).get(reference.record_id)
            if record is None or record.fingerprint != reference.expected_record_fingerprint:
                raise DomainError("CONFLICT", "Pending recording trace differs", 409)
            runs = [item.run for item in record.closed_runs]
            if record.position.residency is not None:
                runs.extend(record.position.residency.open_runs)
            selected = [value for value in runs if value.id == reference.run_id]
            if len(selected) != 1:
                raise DomainError("CONFLICT", "Pending recording run is unavailable", 409)
            run(selected[0])
    for id in partitions:
        progress = RecordingPlanRepository(db).get(id)
        if progress is None:
            raise DomainError("CONFLICT", "Pending partition plan disappeared", 409)
        run(progress.plan.parent_run)
    check_deadline()
    dispatch = StableDispatchRepository(db)
    stable_bytes = real_stable = 0
    for keys in batched(stable, MAX_PENDING_WORK):
        check_deadline()
        stable_plans = StableWindowPlanRepository(db).get_many(
            keys, max_bytes=MAX_REVIEWED_STABLE_BYTES - stable_bytes
        )
        attempts = dispatch.get_many(keys)
        attempt_events = dispatch.events(tuple(attempts.values()))
        for key in keys:
            check_deadline()
            plan = stable_plans.get(key)
            if plan is None:
                raise DomainError("CONFLICT", "Pending stable plan disappeared", 409)
            stable_bytes += len(canonical_trace(plan).encode())
            attempt = attempts.get(key)
            if terminal_insufficient_layout(
                plan, attempt, attempt_events.get(str(attempt.event_id)) if attempt else None
            ):
                continue
            real_stable += 1
            if real_stable > MAX_PENDING_WORK:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Pending source inventory exceeds its budget", 503
                )
            point = plan.witness.parent_run.first
            consider(point.agent_id, point.node_id, observed_replay_floor(db, plan.witness))
    for key in acceptances:
        accepted = StableWindowAcceptanceRepository(db).get(key)
        if accepted is None:
            raise DomainError("CONFLICT", "Unrecorded acceptance disappeared", 409)
        original = accepted.proof.original
        point = original.parent_run.first
        consider(point.agent_id, point.node_id, observed_replay_floor(db, original))
    builds = repo.coverage_build_ids(source.node_id, MAX_REVIEWED_BUILDS + 1)
    if len(builds) > MAX_REVIEWED_BUILDS:
        raise DomainError(
            "DEPENDENCY_UNAVAILABLE", "Build source inventory exceeds its budget", 503
        )
    sealed = empty = abandoned = 0
    stopped = frozenset(
        id
        for batch in batched(builds, 128)
        for id in BuildLifecycleRepository(db).abandoned_ids(batch)
    )

    def reviewed_builds() -> Iterator[
        tuple[
            StoredCoverageBuild,
            CompletedBuildSeal | None,
            LiveBuildBinding | None,
            DaySnapshotProvenance | None,
        ]
    ]:
        for keys in batched(builds, BUILD_READ_BATCH):
            check_deadline()
            plans = CoverageBuildRepository(db).get_many(keys)
            if any(key not in plans or plans[key].source.query != source for key in keys):
                raise DomainError("CONFLICT", "Coverage build source differs", 409)
            seal_keys = tuple(
                key
                for key in keys
                if key not in stopped and plans[key].start_revision != plans[key].target_revision
            )
            seals = BuildSealRepository(db).for_plans(seal_keys)
            bindings = BuildInventoryRepository(db).live_sealed_bindings(
                tuple(plans[key].window_id for key in seal_keys)
            )
            retired = DayDetailRepository(db).completed_batch(
                tuple(
                    plans[key].window_id
                    for key in keys
                    if key not in stopped and plans[key].window_id not in bindings
                )
            )
            for key in keys:
                check_deadline()
                plan = plans[key]
                evidence = retired.get(plan.window_id)
                yield (
                    plan,
                    next(seals) if key in seal_keys else None,
                    bindings.get(plan.window_id),
                    evidence[1] if evidence else None,
                )

    for build, seal, binding, retired_day in reviewed_builds():
        if build.request.id in stopped:
            if checked_abandoned_build_in_transaction(db, build) is None:
                raise DomainError("CONFLICT", "Abandoned build inventory differs", 409)
            abandoned += 1
            continue
        if binding is not None and seal is not None and binding.matches(build, seal):
            sealed += 1
            continue
        saved = retired_day or UsageWindowRepository(db).retained(build.window_id)
        if saved is not None and build.target_revision == build.start_revision:
            window = saved.window if isinstance(saved, StoredUsageWindow) else saved
            if (
                window.query != build.request.query
                or window.source != build.source
                or window.configuration != build.configuration
                or window.prefix_checkpoint != build.request.prefix_checkpoint
                or window.ledger != build.request.ledger
                or window.identity_revision != build.identity_revision
            ):
                raise DomainError("CONFLICT", "Empty saved build binding differs", 409)
            empty += 1
            continue
        if saved is not None and check_seal_binding(build, saved, seal) is not None:
            sealed += 1
            continue
        prefix = build.request.prefix_checkpoint
        first = prefix.last_seq + 1 if prefix else build.configuration.trace.initial_after_seq + 1
        if prefix is not None:
            checkpoint = SourcePrefixRepository(db).checked(
                prefix, build.configuration.trace, build.request.query.start_at
            )
            proof = checkpoint.proofs[-1]
            tail = UsageTraceRepository(db).source_reference_at(proof.request.record_id)
            if (
                tail is None
                or tail.record_fingerprint != proof.request.expected_record_fingerprint
                or tail.configuration != build.configuration.trace
                or (tail.revision, tail.after_seq) != (prefix.through_revision, prefix.last_seq)
            ):
                raise DomainError("CONFLICT", "Build source checkpoint trace differs", 409)
            anchor = _earliest_replay_source(tail, db)
            if anchor is not None:
                first = min(first, anchor)
        consider(source.agent_id, source.node_id, first)
    check_deadline()
    return RecordingSourceRequirements(
        source=source,
        inspected_jobs=len(jobs),
        inspected_partition_plans=len(partitions),
        inspected_stable_plans=len(stable),
        inspected_acceptances=len(acceptances),
        inspected_builds=len(builds),
        sealed_builds=sealed,
        empty_completed_builds=empty,
        abandoned_builds=abandoned,
        superseded_streams=superseded_streams,
        earliest_required_seq=earliest,
    )
