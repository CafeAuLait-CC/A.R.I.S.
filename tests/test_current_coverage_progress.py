from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete

from aris.core.access.models import RoleBinding
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_schemas import AdvanceCoverageStream, CreateCoverageStream
from aris.modules.lyra.coverage_stream_service import CoverageStreamService
from aris.modules.lyra.current_coverage_progress import CurrentDayCoverageQuery
from aris.modules.lyra.current_coverage_progress_service import CurrentDayCoverageService
from tests.test_administration import NOW
from tests.test_coverage_fragments import (
    adjustments,
    admin_state,
    closed,
    consumer,
    coverage,
    derivations,
    fragments,
    history_state,
    ledger,
    partition_recording,
)
from tests.test_recorded_usage import reading_service
from tests.test_trace_consumer import CONTEXT

__all__ = [
    "admin_state",
    "adjustments",
    "closed",
    "consumer",
    "coverage",
    "derivations",
    "fragments",
    "history_state",
    "ledger",
    "partition_recording",
]


def test_day_progress_is_scoped_nonpersonal_and_rechecks_permission_after_its_snapshot(
    fragments, monkeypatch
):
    capture, state = fragments
    _, actor, other, ids = reading_service(state.ledger)
    reader = CurrentDayCoverageService(capture.sessions, clock=capture.coverage.clock)
    config = capture.coverage.configuration
    query = CurrentDayCoverageQuery(
        node_id="node-a",
        timezone="UTC",
        at=NOW + timedelta(seconds=79),
        expected_configuration_fingerprint=config.fingerprint,
    )
    assert reader.read(actor, query).state == "not_started"
    day = coverage_day_query("node-a", NOW.date(), "UTC")
    service = CoverageStreamService(capture)
    initial = service.create(
        CONTEXT,
        CreateCoverageStream(
            id=coverage_day_id(config.fingerprint, day),
            query=day,
            expected_configuration_fingerprint=config.fingerprint,
        ),
    )
    service.advance(
        CONTEXT,
        AdvanceCoverageStream(
            id=uuid4(),
            stream_id=initial.plan.request.id,
            expected_stream_fingerprint=initial.plan.fingerprint,
            expected_revision=0,
            expected_position_fingerprint=initial.position.fingerprint,
        ),
    )
    progress = reader.read(actor, query)
    assert progress.processed_until == NOW + timedelta(seconds=40)
    assert progress.pending_batches == 1 and progress.has_unknown
    assert progress.state == "processing"
    assert not progress.quota_usage_available
    assert (
        str(other) not in progress.model_dump_json()
        and "linux-user" not in progress.model_dump_json()
    )
    with pytest.raises(DomainError) as denied:
        reader.read(actor, query.model_copy(update={"node_id": "node-b"}))
    assert denied.value.code == "PERMISSION_DENIED"
    original = CoverageStreamRepository.get

    def revoke(repo, id):
        result = original(repo, id)
        with reader.sessions.begin() as db:
            db.execute(delete(RoleBinding).where(RoleBinding.id == ids["binding"]))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(CoverageStreamRepository, "get", revoke)
        with pytest.raises(DomainError) as denied:
            reader.read(actor, query)
        assert denied.value.code == "PERMISSION_DENIED"
