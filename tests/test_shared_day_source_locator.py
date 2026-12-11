"""Select signed-report days, bounded raw ranges and unopened cells under node authority."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.shared_day_source_locator import SharedDaySourceLocator
from tests.test_sealed_week_reader import closed_shared_week as closed_shared_week
from tests.test_sealed_week_reader import members as members


def test_published_day_range_is_authorized_bounded_and_excludes_receipted_cells(
    closed_shared_week, monkeypatch
):
    s = closed_shared_week
    locator = SharedDaySourceLocator(s.sources)
    day = s.period.report.days[2].day
    scope = s.plan.id, s.reference, s.reference, day
    start = s.reviewed.window.query.start_at
    end = start + timedelta(seconds=20)
    packet_count = 512
    looked_up = []

    def nearby(db, source, edge, ceiling):
        assert source == s.reviewed.window.source.query
        looked_up.append(edge)
        if edge == start:
            return ((1, edge - timedelta(seconds=1)), (2, edge))
        assert edge == end
        return ((packet_count - 1, edge), (packet_count, edge + timedelta(seconds=1)))

    def metadata(db, source, first, last):
        assert (first, last) == (1, 512)
        return [SimpleNamespace(received_at=s.reviewed.window.source.read_at)] * 512

    monkeypatch.setattr(s.sources.archive, "nearby_compute_times_in_transaction", nearby)
    monkeypatch.setattr(s.sources.archive, "context_samples_in_transaction", metadata)
    with s.manager.sessions.begin() as db:
        member = ActorContext(actor_id=s.member, request_id="own")
        with pytest.raises(DomainError) as denied:
            locator.locate_in_transaction(db, member, *scope)
        assert denied.value.code == "PERMISSION_DENIED"
        with pytest.raises(DomainError) as stale:
            locator.locate_in_transaction(
                db,
                s.actor,
                s.plan.id,
                s.reference,
                s.reference.model_copy(update={"fingerprint": "0" * 64}),
                day,
            )
        assert stale.value.code == "CONFLICT"
        with pytest.raises(DomainError) as outside:
            locator.locate_in_transaction(db, s.actor, *scope[:3], day + timedelta(days=8))
        assert outside.value.code == "NOT_FOUND"
        assert not looked_up
        (located,) = locator.locate_in_transaction(db, s.actor, *scope)
        assert (located.request.first_seq, located.request.last_seq, located.cell_count) == (
            1,
            512,
            2,
        )
        assert (located.start_at, located.end_at) == (start, end)
        with pytest.raises(DomainError, match="range changed"):
            locator.preview_in_transaction(db, s.actor, *scope, 1, 511)
        packet_count = 513
        with pytest.raises(DomainError) as too_large:
            locator.locate_in_transaction(db, s.actor, *scope)
        assert too_large.value.code == "SHARED_SOURCE_LIMIT"
        for proof in (s.proof, s.second):
            SharedDaySealRepository(db).add(proof, s.actor, s.now)
        looked_up.clear()
        assert locator.locate_in_transaction(db, s.actor, *scope) == ()
        assert not looked_up


def test_separate_old_uses_can_span_more_than_one_packet_budget(closed_shared_week, monkeypatch):
    s = closed_shared_week
    locator = SharedDaySourceLocator(s.sources)
    day = s.period.report.days[2].day
    start = s.reviewed.window.query.start_at

    def at(seconds):
        return start + timedelta(seconds=seconds)

    # Keep the real published identity, replacing only the range-finder's private
    # interval/input readers to exercise sparse numbering without 1,000 raw packets.
    originals = tuple(c for c in s.reviewed.window.cells if c.reason == "MULTIPLE_OWNERS")
    cells = (
        originals[0],
        originals[1].model_copy(update={"start_at": at(1000), "end_at": at(1020)}),
    )
    source = s.reviewed.window.source.model_copy(update={"highest_committed_seq": 1100})
    window = s.reviewed.window.model_copy(update={"cells": cells, "source": source})
    snapshot = s.reviewed.model_copy(update={"window": window})
    monkeypatch.setattr(UsageWindowRepository, "retained", lambda self, id: snapshot)

    def nearby(db, source, edge, ceiling):
        n = int((edge - start).total_seconds()) + 4
        return (
            (n - 1, edge - timedelta(seconds=1)),
            (n, edge),
            (n + 1, edge + timedelta(seconds=1)),
        )

    monkeypatch.setattr(s.sources.archive, "nearby_compute_times_in_transaction", nearby)
    monkeypatch.setattr(
        s.sources.archive,
        "context_samples_in_transaction",
        lambda db, source, first, last: (
            [SimpleNamespace(received_at=s.reviewed.window.source.read_at)] * (last - first + 1)
        ),
    )
    with s.manager.sessions() as db:
        result = locator.locate_in_transaction(
            db, s.actor, s.plan.id, s.reference, s.reference, day
        )
        assert [(r.request.first_seq, r.request.last_seq, r.cell_count) for r in result] == [
            (3, 25, 1),
            (1003, 1025, 1),
        ]
