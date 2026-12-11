from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, update
from sqlalchemy.exc import DBAPIError

from aris.core.contracts import DomainError
from aris.modules.lyra.models import UsageRecordingJobRow
from aris.modules.lyra.recording_job_schemas import (
    RecordingJobClaim,
    RecordingJobTarget,
    RecordingWorkSelection,
)
from aris.modules.lyra.recording_job_service import RecordingJobService
from aris.modules.lyra.retention_work_service import recording_source_requirements_in_transaction
from aris.modules.lyra.stable_window_recording_schemas import StableWindowJobRequest
from aris.modules.vega.models import AgentMessage
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery
from tests.test_recording_jobs import LIMITS
from tests.test_stable_window_acceptance import counts, open_reference
from tests.test_stable_window_recording import (
    acceptance,
    admin_state,
    derivations,
    history_state,
    ledger,
    partition_recording,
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


@pytest.fixture
def stable_jobs(stable_recording):
    service, request, (app, _, fixture) = stable_recording
    accepted = app.accept(POST, open_reference(app, request))
    fixed = StableWindowJobRequest.from_acceptance(app.exact(accepted.key))
    queue = RecordingJobService(
        service.sessions,
        fixture[3],
        limits=LIMITS,
        partition_recorder=fixture[0],
        stable_recorder=service,
        clock=service.acceptances.clock,
    )
    selection = RecordingWorkSelection(
        recording_configuration_fingerprint=fixed.expected_recording_configuration_fingerprint,
        partition_method_fingerprint=fixture[0].evidence.method.fingerprint,
        stable_method_fingerprint=fixed.expected_method_fingerprint,
        include_closed_runs=False,
    )
    return queue, fixed, service, app, fixture, selection


def test_mixed_queue_skips_unconfigured_or_different_stable_work_and_reuses_exact_old_measurement(
    stable_jobs,
):
    queue, request, service, app, fixture, selection = stable_jobs
    original = app.exact(request.key).proof.original
    source = UsageArchiveHeadQuery(
        agent_id=original.parent_run.first.agent_id, node_id=original.parent_run.first.node_id
    )
    with service.sessions() as db:
        unposted = recording_source_requirements_in_transaction(
            db, source, deadline=monotonic() + 5
        )
    assert unposted.inspected_acceptances >= 1
    assert unposted.earliest_required_seq <= original.verified_first_seq
    queue.enqueue(POST, request)
    queue.enqueue(POST, fixture[1])
    before = counts(app)
    queue.stable_recorder = None
    assert queue.claim(POST, selection=selection) is None
    assert queue.exact(request.id).attempts == 0 and counts(app) == before
    queue.stable_recorder = service
    for wrong in (
        selection.model_copy(update={"stable_method_fingerprint": "f" * 64}),
        selection.model_copy(update={"recording_configuration_fingerprint": "f" * 64}),
    ):
        assert queue.claim(POST, selection=wrong) is None
    queued = queue.exact(request.id)
    claim = queue.claim(
        POST,
        selection=selection,
        target=RecordingJobTarget(
            id=request.id,
            expected_version=queued.version,
            expected_request_fingerprint=queued.request_fingerprint,
        ),
    )
    assert isinstance(claim, RecordingJobClaim) and claim.id == request.id
    result = queue.execute(POST, claim)
    assert result.state == "completed" and result.recording_id == request.id
    assert queue.exact(request.id).recording_fingerprint == result.recording_fingerprint
    old = queue.claim(
        POST,
        selection=selection.model_copy(
            update={"include_closed_runs": True, "stable_method_fingerprint": None}
        ),
    )
    assert old.id == fixture[1].id
    assert queue.execute(POST, old).state == "completed"
    assert counts(app)[-1] == before[-1] + 1
    with service.sessions() as db:
        posted = recording_source_requirements_in_transaction(db, source, deadline=monotonic() + 5)
    assert posted.inspected_acceptances == unposted.inspected_acceptances - 1
    assert queue.enqueue(POST, request).duplicate


def test_fixed_job_metadata_cannot_override_first_acceptance(stable_jobs):
    queue, request, _, app, _, _ = stable_jobs
    before = counts(app)
    for field, value in (
        ("expected_recording_configuration_fingerprint", "f" * 64),
        ("expected_method_fingerprint", "f" * 64),
        ("expected_acceptance_fingerprint", "f" * 64),
        ("key", "f" * 64),
        ("source_cutoff", request.source_cutoff + timedelta(seconds=1)),
    ):
        with pytest.raises(DomainError) as error:
            queue.enqueue(POST, request.model_copy(update={field: value}))
        assert error.value.code == "CONFLICT" and counts(app) == before
    queued = queue.enqueue(POST, request)
    assert queued.job.request == request and queued.job.state == "queued"


@pytest.mark.parametrize("recovery_succeeds", [True, False])
def test_exhausted_stable_job_gets_one_reviewed_attempt(
    stable_jobs, monkeypatch, recovery_succeeds
):
    queue, request, service, app, _, selection = stable_jobs
    queue.limits = LIMITS.model_copy(update={"max_attempts": 1})
    queue.enqueue(POST, request)
    before = counts(app)

    def unavailable(*args):
        raise DomainError("DEPENDENCY_UNAVAILABLE", "fixture loss of source", 503)

    with monkeypatch.context() as patch:
        patch.setattr(service, "record_in_transaction", unavailable)
        assert queue.execute(POST, queue.claim(POST, selection=selection)).state == "failed"
    failed = queue.exact(request.id)
    target = RecordingJobTarget(
        id=request.id,
        expected_version=failed.version,
        expected_request_fingerprint=failed.request_fingerprint,
    )
    assert queue.claim(POST, selection=selection) is None
    with pytest.raises(DomainError, match="not eligible"):
        queue.recover_failed_stable_job(POST, target.model_copy(update={"expected_version": 1}))
    with monkeypatch.context() as patch:
        patch.setattr(app, "verified_in_transaction", unavailable)
        with pytest.raises(DomainError, match="loss of source"):
            queue.recover_failed_stable_job(POST, target)
    assert queue.exact(request.id) == failed and counts(app)[-2:] == before[-2:]

    claim = queue.recover_failed_stable_job(POST, target)
    assert claim.attempt == failed.attempts + 1 and claim.id == failed.request.id
    with pytest.raises(DomainError, match="not eligible"):
        queue.recover_failed_stable_job(POST, target)
    if recovery_succeeds:
        assert queue.execute(POST, claim).state == "completed"
        assert counts(app)[-2:] == tuple(n + 1 for n in before[-2:])
    else:
        monkeypatch.setattr(service, "record_in_transaction", unavailable)
        assert queue.execute(POST, claim).state == "failed"
        again = queue.exact(request.id)
        # Even a later change of retry limits cannot authorize another recovery.
        queue.limits = LIMITS.model_copy(update={"max_attempts": again.attempts})
        with pytest.raises(DomainError, match="not eligible"):
            queue.recover_failed_stable_job(
                POST, target.model_copy(update={"expected_version": again.version})
            )
        assert queue.exact(request.id) == again and counts(app)[-2:] == before[-2:]


def test_failure_after_measurement_rolls_back_execution_and_retries_same_job(
    stable_jobs, monkeypatch
):
    queue, request, service, app, fixture, selection = stable_jobs
    queue.enqueue(POST, request)
    before = counts(app)
    original = service.record_in_transaction

    def fail(*args):
        original(*args)
        raise DomainError("DEPENDENCY_UNAVAILABLE", "fixture after measurement", 503)

    with monkeypatch.context() as patch:
        patch.setattr(service, "record_in_transaction", fail)
        result = queue.execute(POST, queue.claim(POST, selection=selection))
    assert result.state == "retry" and counts(app)[-2:] == before[-2:]
    assert queue.exact(request.id).attempts == 1
    fixture[4]["now"] += timedelta(seconds=2)
    rebuilt = RecordingJobService(
        queue.sessions, queue.recorder, stable_recorder=service, limits=LIMITS, clock=queue.clock
    )
    retry = rebuilt.claim(POST, selection=selection)
    assert retry.id == request.id and retry.attempt == 2
    assert rebuilt.execute(POST, retry).state == "completed"
    assert counts(app)[-2:] == tuple(value + 1 for value in before[-2:])


def test_expired_lease_is_fenced_and_completed_history_survives_handler_pause_and_raw_retention(
    stable_jobs,
):
    queue, request, service, app, fixture, selection = stable_jobs
    queue.enqueue(POST, request)
    stale = queue.claim(POST, selection=selection)
    fixture[4]["now"] += timedelta(seconds=LIMITS.lease_seconds + 1)
    current = queue.claim(POST, selection=selection)
    assert current.id == stale.id and current.lease_token != stale.lease_token
    assert queue.execute(POST, stale).state == "lost_claim"
    result = queue.execute(POST, current)
    assert result.state == "completed"
    before = counts(app)
    queue.stable_recorder = None
    service.ledger.configuration = app.configuration = None
    with queue.sessions.begin() as db:
        db.execute(delete(AgentMessage).where(AgentMessage.seq == 3))
    assert queue.exact(request.id).recording_fingerprint == result.recording_fingerprint
    assert queue.execute(POST, current) == result and counts(app) == before


def test_job_foreign_key_migration_preserves_old_rows_and_input_guards(stable_jobs, monkeypatch):
    queue, request, _, _, fixture, _ = stable_jobs
    old = queue.enqueue(POST, fixture[1])
    assert queue.execute(POST, queue.claim(POST)).state == "completed"
    previous = queue.exact(old.job.request.id)
    with monkeypatch.context() as environment:
        environment.setenv(
            "ARIS_DATABASE_URL", queue.sessions.kw["bind"].url.render_as_string(hide_password=False)
        )
        command.downgrade(Config("alembic.ini"), "0035")
        command.upgrade(Config("alembic.ini"), "head")
        command.check(Config("alembic.ini"))
        assert queue.exact(previous.request.id) == previous
        queue.enqueue(POST, request)
        with pytest.raises(RuntimeError, match="stable recording jobs prevent downgrade"):
            command.downgrade(Config("alembic.ini"), "0035")
    with pytest.raises(DBAPIError), queue.sessions.begin() as db:
        db.execute(update(UsageRecordingJobRow).values(canonical_request="{}"))


def test_postgresql_stable_job_execution_commits_one_result_under_competing_workers(
    stable_jobs, database_url, monkeypatch
):
    if not database_url.startswith("postgresql"):
        pytest.skip("requires real row locking")
    queue, request, _, app, _, selection = stable_jobs
    queue.enqueue(POST, request)
    claim = queue.claim(POST, selection=selection)
    before = counts(app)
    entered, release = Event(), Event()
    original = queue.stable_recorder.record_in_transaction

    def held(*args):
        entered.set()
        assert release.wait(5), "competing execution did not finish its bounded lock attempt"
        return original(*args)

    monkeypatch.setattr(queue.stable_recorder, "record_in_transaction", held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(queue.execute, POST, claim)
        assert entered.wait(5)
        try:
            loser = pool.submit(queue.execute, POST, claim)
            with pytest.raises(DomainError) as rejected:
                loser.result(timeout=3)
            assert rejected.value.code == "RETRYABLE_DATABASE_ERROR"
        finally:
            release.set()
        completed = winner.result(timeout=5)
    assert completed.state == "completed"
    # A bounded lock timeout is retryable; the original claim then returns the
    # committed receipt without executing or charging the measurement twice.
    assert queue.execute(POST, claim) == completed
    assert counts(app)[-2:] == tuple(value + 1 for value in before[-2:])
    assert queue.exact(request.id).attempts == 1
