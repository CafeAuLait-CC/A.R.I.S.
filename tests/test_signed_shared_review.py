from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, func, select

from aris.core.access.models import Permission, Role, RolePermission
from aris.core.audit import AuditEntry
from aris.core.commands.schemas import ActorContext, CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.nova.report_correction_commands import ReviewSharedWeekCommand
from aris.modules.nova.report_correction_models import SharedWeekCandidateRow
from aris.modules.nova.report_correction_repo import ReportPublicationRepository
from aris.modules.nova.report_correction_schemas import ReviewSharedWeek
from aris.modules.nova.report_correction_work import ReportCorrectionWorkService
from aris.modules.nova.shared_week_candidate_repo import ACTION
from aris.modules.nova.shared_week_candidates import SharedWeekCandidateService
from tests.test_member_portal_core import members as members
from tests.test_sealed_week_reader import closed_shared_week as closed_shared_week


def test_review_requires_signed_current_seals_and_never_publishes(closed_shared_week, monkeypatch):
    s = closed_shared_week
    reviews = SharedWeekCandidateService(s.sources)
    commands = CommandService(
        s.manager.sessions,
        (ReviewSharedWeekCommand(ReportCorrectionWorkService(s.sources, enabled=True)),),
        confirmation_key=SecretStr("test-shared-review-confirmation-key" * 2),
        clock=s.sources.clock,
    )
    member = ActorContext(actor_id=s.member, request_id="ordinary-member")

    def availability(actor=s.actor):
        with s.manager.sessions() as db:
            with monkeypatch.context() as patched:
                patched.setattr(
                    UsageWindowRepository,
                    "get",
                    lambda *args: pytest.fail("Availability reopened GPU history"),
                )
                return reviews.availability_in_transaction(
                    db, actor, s.plan.id, s.reference, s.reference
                )

    def submit(actor, fingerprint):
        params = ReviewSharedWeek(
            plan_id=s.plan.id,
            original=s.reference,
            selected=s.reference,
            expected_projection_fingerprint=fingerprint,
        )
        return commands.execute(
            CommandContext(**actor.model_dump(), idempotency_key=str(uuid4())),
            CommandRequest(
                command="usage.review_shared_week",
                scope=s.plan.calendar.scope,
                parameters=params.model_dump(mode="json"),
            ),
        )

    def counts():
        with s.manager.sessions() as db:
            assert ReportPublicationRepository(db).current(s.period.id) is None
            return (
                db.scalar(select(func.count()).select_from(SharedWeekCandidateRow)),
                db.scalar(
                    select(func.count()).select_from(AuditEntry).where(AuditEntry.action == ACTION)
                ),
            )

    def confirm(pending):
        return commands.confirm(
            s.actor, ConfirmCommand(command_id=pending.command_id, proof=pending.proof)
        )

    assert availability() == (False, None)
    with pytest.raises(DomainError) as denied:
        availability(member)
    assert denied.value.code == "PERMISSION_DENIED"
    with s.manager.sessions.begin() as db:
        SharedDaySealRepository(db).add(s.proof, s.actor, s.now)
    assert availability() == (True, None)
    old = s.reader.read(s.actor, s.plan.id, s.reference, s.reference)
    with pytest.raises(DomainError) as denied:
        submit(member, old.fingerprint)
    assert denied.value.code == "PERMISSION_DENIED"
    pending = submit(s.actor, old.fingerprint)
    assert counts() == (0, 0)
    with s.manager.sessions.begin() as db:
        SharedDaySealRepository(db).add(s.second, s.actor, s.now)
    with pytest.raises(DomainError) as stale:
        confirm(pending)
    assert stale.value.code == "CONFLICT" and counts() == (0, 0)
    final = s.reader.read(s.actor, s.plan.id, s.reference, s.reference)
    assert final.fingerprint != old.fingerprint
    valid = submit(s.actor, final.fingerprint)
    with pytest.raises(DomainError):
        commands.confirm(member, ConfirmCommand(command_id=valid.command_id, proof=valid.proof))
    assert counts() == (0, 0)
    with s.manager.sessions.begin() as db:
        permission = db.scalar(
            select(Permission.id).where(Permission.name == "usage.correct_reports")
        )
        role = db.scalar(select(Role.id).where(Role.name == "admin"))
        db.execute(
            delete(RolePermission).where(
                RolePermission.role_id == role, RolePermission.permission_id == permission
            )
        )
    with pytest.raises(DomainError) as revoked:
        confirm(valid)
    assert revoked.value.code == "PERMISSION_DENIED" and counts() == (0, 0)
    with s.manager.sessions.begin() as db:
        db.add(RolePermission(role_id=role, permission_id=permission))
    valid = submit(s.actor, final.fingerprint)
    result = confirm(valid)
    assert result.state == "succeeded"
    assert result.result == {
        "original_report_id": str(s.period.id),
        "projection_fingerprint": final.fingerprint,
        "reviewed_days": 1,
        "published": False,
    }
    assert availability() == (False, final.fingerprint)
    assert confirm(valid).result == result.result and counts() == (1, 1)
