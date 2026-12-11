"""Mix verified ordinary day publication with an independently reviewed shared date."""

from datetime import timedelta
from uuid import uuid4

from aris.core.commands.schemas import CommandContext, CommandRequest, ConfirmCommand
from aris.modules.nova.published_shared_day import PublishedSharedDay
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_correction_schemas import (
    ReportCorrectionChoice,
    ReportVersionReference,
)
from aris.modules.nova.shared_week_candidates import SharedWeekCandidateService
from tests.test_report_corrections import add_usage, prepare, publish, ready
from tests.test_report_corrections import corrections as corrections
from tests.test_weekly_coverage_schedule import (
    admin_state,
    derivations,
    history_state,
    ledger,
    partition_recording,
)

__all__ = ["admin_state", "derivations", "history_state", "ledger", "partition_recording"]


def test_ordinary_day_selections_survive_shared_publication_in_both_directions(
    corrections, monkeypatch
):
    p = corrections
    first_day = p.original.week
    second_day = first_day + timedelta(days=1)
    shared_source = p.original.report.days[4]
    for day in (first_day, second_day):
        add_usage(p, day)
    first = ready(p, prepare(p, first_day).result["work_id"])
    second = ready(p, prepare(p, second_day).result["work_id"])
    ordinary = publish(p, "use_revision", work=first)
    assert not ordinary.shared_days
    shared_day = PublishedSharedDay(
        source=shared_source,
        coverage=shared_source.coverage,
        candidate_fingerprint="f" * 64,
        revision_fingerprint="a" * 64,
        transfers=(),
    )

    # The seal-to-verified-candidate path is exercised separately with real interval evidence.
    def reviewed(self, db, actor, plan, original, selected, fingerprint):
        assert selected == ordinary.reference and fingerprint == shared_day.candidate_fingerprint
        return (shared_day,)

    monkeypatch.setattr(SharedWeekCandidateService, "publication_days", reviewed)
    choice = ReportCorrectionChoice(
        plan_id=p.definition.id,
        original=ReportVersionReference(id=p.original.id, fingerprint=p.original.fingerprint),
        expected_current=ordinary.reference,
        action="use_shared_candidate",
        candidate_fingerprint=shared_day.candidate_fingerprint,
    )
    pending = p.commands.execute(
        CommandContext(**p.actor.model_dump(), idempotency_key=str(uuid4())),
        CommandRequest(
            command="usage.publish_report_correction",
            scope=p.definition.calendar.scope,
            parameters=choice.model_dump(mode="json"),
        ),
    )
    assert (
        p.commands.confirm(
            p.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
        ).state
        == "succeeded"
    )
    with p.schedules.sessions() as db:
        shared = p.current = ReportPublicationRepository(db).current(p.original.id)
    assert shared.selected_days == ordinary.selected_days and shared.shared_days == (shared_day,)
    latest = publish(p, "use_revision", work=second)
    assert tuple(d.day for d in latest.selected_days) == (first_day, second_day)
    assert latest.shared_days == (shared_day,)
    assert latest.report.days[0] == shared.report.days[0]
    assert latest.report.days[1] != shared.report.days[1]
    assert latest.report.days[2:] == ordinary.report.days[2:]
    reverted = publish(p, "use_original_day", day=first_day)
    assert reverted.shared_days == (shared_day,) and reverted.selected_days == (
        latest.selected_days[1],
    )
    assert reverted.report.days[0] == p.original.report.days[0]
    assert reverted.report.days[1:] == latest.report.days[1:]
    original = publish(p, "use_original_week")
    assert not original.selected_days and not original.shared_days
    assert original.report == p.original.report
