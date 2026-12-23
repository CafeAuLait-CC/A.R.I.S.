from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from aris.core.access.models import RoleBinding
from aris.core.commands.schemas import CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.modules.lyra.current_coverage_progress_service import CurrentDayCoverageService
from aris.modules.lyra.current_period_service import CurrentPeriodCoverageService
from aris.modules.lyra.indexed_usage_service import IndexedUsageHistoryService
from aris.modules.nova.models import (
    PolicyPublicationRow,
    PolicySourceApprovalRow,
    PolicySourceVersion,
)
from aris.modules.nova.own_policy_usage import OwnPolicyUsageService
from aris.modules.nova.policy_catalog_schemas import PolicySourceReference
from aris.modules.nova.policy_catalog_service import GLOBAL_SCOPE
from aris.modules.nova.policy_enforcement_models import PolicyEnforcementRow
from aris.modules.nova.quota_settings_commands import UpdateQuotaSettingsCommand
from aris.modules.nova.quota_settings_models import QuotaSettingsRow
from aris.modules.nova.quota_settings_repo import ActiveQuotaRepository
from aris.modules.nova.quota_settings_schemas import QuotaSettingsHistoryQuery, UpdateQuotaSettings
from aris.modules.nova.quota_settings_service import (
    QuotaSettingsService,
    idle_reclaim_in_transaction,
)
from tests.test_formal_quota_admission import (
    adjustments,
    admin_state,
    approval,
    approval_review,
    booking_source,
    catalog_state,
    closed,
    command_state,
    coverage,
    create_booking,
    derivations,
    evidence,
    history_state,
    history_surface,
    ledger,
    publication,
    recording,
    review_surface,
    windows,
)

__all__ = [
    "adjustments",
    "admin_state",
    "approval",
    "approval_review",
    "catalog_state",
    "closed",
    "command_state",
    "coverage",
    "derivations",
    "evidence",
    "history_state",
    "history_surface",
    "ledger",
    "publication",
    "recording",
    "review_surface",
    "windows",
]


def workspace(publication, coverage):
    booking = booking_source(publication, coverage)
    f = booking.f
    service = QuotaSettingsService(
        f.p.service.catalog, f.service.requirements.runtime, clock=f.p.service.catalog.clock
    )
    bus = CommandService(
        service.sessions,
        [UpdateQuotaSettingsCommand(service)],
        confirmation_key=SecretStr("fixture-direct-settings-key-123456789012345"),
        clock=service.clock,
    )
    return SimpleNamespace(b=booking, f=f, service=service, bus=bus, actor=f.p.actor)


def change(w, *, limit=None, **rules):
    snapshot = w.service.read(w.actor, w.service.runtime.name)
    values = w.service.values(snapshot.source).model_dump(mode="json")
    if limit is not None:
        for row in values["limits"]:
            row["limit"] = limit
    values["reservation"].update(rules)
    return UpdateQuotaSettings(
        name=snapshot.name,
        expected_current=snapshot.current,
        expected_runtime_fingerprint=snapshot.runtime_fingerprint,
        expected_catalog_version=snapshot.latest_catalog_version,
        values=values,
    )


def pending(w, request):
    return w.bus.execute(
        CommandContext(
            actor_id=w.actor.actor_id, request_id="direct-settings", idempotency_key=str(uuid4())
        ),
        CommandRequest(
            command="policy.update_quota_settings",
            scope=GLOBAL_SCOPE,
            parameters=request.model_dump(mode="json"),
        ),
    )


def save(w, proposal):
    return w.bus.confirm(
        w.actor, ConfirmCommand(command_id=proposal.command_id, proof=proposal.proof)
    )


def rows(w):
    with w.service.sessions() as db:
        return {
            model.__tablename__: tuple(sorted(db.scalars(select(model.__table__.c.id))))
            for model in (
                QuotaSettingsRow,
                PolicySourceVersion,
                PolicySourceApprovalRow,
                PolicyPublicationRow,
                PolicyEnforcementRow,
            )
        }


IDLE = {
    "mode": "enabled",
    "observation_seconds": 900,
    "grace_seconds": 600,
    "utilization_below_percent": 1,
    "action": "release_reservation",
}


def idle_change(w, rule):
    request = change(w).model_dump(mode="json")
    request["values"]["idle_reclaim"] = rule
    return UpdateQuotaSettings.model_validate(request)


def active_idle(w):
    with w.service.sessions() as db:
        return idle_reclaim_in_transaction(db, w.service.runtime, w.service.clock())


def test_idle_release_needs_confirmation_and_only_accepts_supported_values(publication, coverage):
    w = workspace(publication, coverage)
    previous = w.service.read(w.actor, w.service.runtime.name)
    assert previous.effective_idle_reclaim.mode == "disabled"
    for changes in (
        {"observation_seconds": 30},
        {"observation_seconds": 7260},
        {"grace_seconds": 0},
        {"grace_seconds": 61},
        {"grace_seconds": True},
        {"utilization_below_percent": 10},
        {"action": "stop_process"},
        {"ignore_processes": True},
    ):
        with pytest.raises(ValidationError):
            idle_change(w, {**IDLE, **changes})
    proposal = pending(w, idle_change(w, IDLE))
    assert proposal.state == "awaiting_confirmation" and active_idle(w) is None
    assert save(w, proposal).state == "succeeded"
    current = w.service.read(w.actor, previous.name)
    assert active_idle(w) == (
        current.current.id,
        current.changed_at,
        current.effective_idle_reclaim,
    )
    assert current.source.spec.idle_reclaim.model_dump(mode="json") == IDLE
    assert current.source.spec.quota == previous.source.spec.quota
    assert current.source.spec.reservation == previous.source.spec.reservation
    assert create_booking(w.b).state == "succeeded"
    assert not w.service.preview(w.actor, change(w)).changed
    adjusted = {**IDLE, "grace_seconds": 1200}
    assert save(w, pending(w, idle_change(w, adjusted))).state == "succeeded"
    assert active_idle(w)[2].grace_seconds == 1200
    assert save(w, pending(w, idle_change(w, {"mode": "disabled"}))).state == "succeeded"
    assert active_idle(w) is None


def test_idle_initial_selection_takes_effect_only_at_pinned_version_and_time(
    publication, coverage, monkeypatch
):
    w = workspace(publication, coverage)
    original = w.service.read(w.actor, w.service.runtime.name)
    before = rows(w)
    monkeypatch.setenv("ARIS_IDLE_INITIAL_SELECTION", str(uuid4()))
    assert active_idle(w) is None
    monkeypatch.setenv("ARIS_IDLE_INITIAL_SELECTION", str(original.current.id))
    for invalid in ("", "2026-01-02", (w.service.clock() + timedelta(hours=1)).isoformat()):
        monkeypatch.setenv("ARIS_IDLE_INITIAL_FROM", invalid)
        with pytest.raises(DomainError):
            active_idle(w)
    start = w.service.clock()
    monkeypatch.setenv("ARIS_IDLE_INITIAL_FROM", start.isoformat())
    live = w.service.read(w.actor, original.name)
    assert live.source == original.source and live.current == original.current
    assert live.effective_idle_reclaim.model_dump(mode="json") == IDLE
    assert live.changed_at == start
    assert active_idle(w) == (original.current.id, start, live.effective_idle_reclaim)
    assert not w.service.preview(w.actor, idle_change(w, IDLE)).changed
    legacy = change(w).model_dump(mode="json")
    del legacy["values"]["idle_reclaim"]
    request = UpdateQuotaSettings.model_validate(legacy)
    assert request.model_dump(mode="json") == legacy
    with pytest.raises(DomainError) as exc:
        w.service.preview(w.actor, request)
    assert exc.value.code == "CONFLICT" and rows(w) == before
    disable = idle_change(w, {"mode": "disabled"})
    assert w.service.preview(w.actor, disable).changed
    assert save(w, pending(w, disable)).state == "succeeded"
    assert active_idle(w) is None
    assert w.service.read(w.actor, original.name).effective_idle_reclaim.mode == "disabled"


def test_direct_edit_needs_one_confirmation_and_preserves_original_authority(publication, coverage):
    w = workspace(publication, coverage)
    before = rows(w)
    original = w.service.read(w.actor, w.service.runtime.name)
    # Old sample/approval expiry must not force an administrator through that workflow again.
    w.f.p.review.now["value"] += timedelta(days=8)
    request = change(w, limit={"kind": "limited", "gpu_seconds": 169 * 3600})
    assert w.service.preview(w.actor, request).changed
    proposal = pending(w, request)
    assert proposal.state == "awaiting_confirmation" and rows(w) == before
    result = save(w, proposal)
    assert result.state == "succeeded" and result.result["changed"]
    assert save(w, proposal).duplicate
    after = rows(w)
    assert len(after["quota_policy_settings"]) == 1
    assert len(after["policy_versions"]) == len(before["policy_versions"]) + 1
    for table in ("policy_source_approvals", "policy_publications", "policy_enforcements"):
        assert after[table] == before[table]
    current = w.service.read(w.actor, request.name)
    assert current.current != original.current
    assert current.source.spec.quota.node_limits[0].limit.gpu_seconds == 169 * 3600
    assert current.source.spec.reservation == original.source.spec.reservation
    assert current.source.spec.gpu_time_weights == original.source.spec.gpu_time_weights
    assert current.source.spec.timezone == original.source.spec.timezone
    assert current.source.spec.role_overrides == original.source.spec.role_overrides
    history = w.service.history(w.actor, QuotaSettingsHistoryQuery(name=request.name, limit=1))
    assert history.items[0].action == "settings_saved" and history.next_before_revision == 2
    old = w.service.history(
        w.actor, QuotaSettingsHistoryQuery(name=request.name, before_revision=2)
    )
    assert old.items[0].reference == original.current


def test_cancel_noop_and_stale_edit_do_not_publish_or_overwrite(publication, coverage):
    w = workspace(publication, coverage)
    before = rows(w)
    same = change(w)
    assert not w.service.preview(w.actor, same).changed
    assert save(w, pending(w, same)).result["changed"] is False and rows(w) == before
    abandoned = pending(w, change(w, max_duration_seconds=7200))
    assert abandoned.state == "awaiting_confirmation" and rows(w) == before
    stale = pending(w, change(w, max_duration_seconds=3600))
    assert save(w, pending(w, change(w, max_duration_seconds=1800))).state == "succeeded"
    saved = rows(w)
    with pytest.raises(DomainError) as error:
        save(w, stale)
    assert error.value.code == "CONFLICT" and rows(w) == saved
    with pytest.raises(DomainError) as legacy:
        w.f.service.preview(w.actor, w.f.query)
    assert legacy.value.code == "CONFLICT"


def test_revoked_publisher_cannot_save_and_failed_save_rolls_back_source(
    publication, coverage, monkeypatch
):
    w = workspace(publication, coverage)
    request = change(w, max_duration_seconds=7200)
    proposal = pending(w, request)
    before = rows(w)
    original = w.service._event

    def denied(db, execution, value):
        original(db, execution, value)
        raise DomainError("PERMISSION_DENIED", "fixture revoked", 403)

    with monkeypatch.context() as patch:
        patch.setattr(w.service, "_event", denied)
        with pytest.raises(DomainError):
            save(w, proposal)
    assert rows(w) == before
    proposal = pending(w, request)
    with w.service.sessions.begin() as db:
        db.execute(delete(RoleBinding).where(RoleBinding.id == w.f.p.binding))
    with pytest.raises(DomainError) as error:
        save(w, proposal)
    assert error.value.code == "PERMISSION_DENIED" and rows(w) == before


def test_new_rules_are_shared_by_actual_booking_and_personal_quota(publication, coverage):
    w = workspace(publication, coverage)
    request = change(w, limit={"kind": "unlimited"}, max_duration_seconds=3600)
    assert save(w, pending(w, request)).state == "succeeded"
    booked = create_booking(w.b)
    assert booked.state == "succeeded"
    current = w.service.read(w.actor, request.name)
    source = w.service.catalog.exact(
        w.actor, PolicySourceReference(name=current.name, version=current.source.metadata.version)
    )
    assert booked.result["reservation"]["policy_version"] == str(source.id)
    method = w.service.runtime.nodes[0]
    own = OwnPolicyUsageService(
        w.service.sessions,
        w.service.runtime.namespace,
        request.name,
        w.service.runtime.nodes,
        IndexedUsageHistoryService(w.service.sessions, clock=w.service.clock),
        clock=w.service.clock,
        enforcement_runtime=w.service.runtime,
        day_progress=CurrentDayCoverageService(w.service.sessions, clock=w.service.clock),
        period_coverage=CurrentPeriodCoverageService(w.service.sessions, clock=w.service.clock),
    )
    value = own.read(w.actor, method.node_id)
    assert value.mode == "enforced" and value.source_version == current.source.metadata.version
    assert value.limit.kind == "unlimited"
    assert (
        save(w, pending(w, change(w, limit={"kind": "limited", "gpu_seconds": 0}))).state
        == "succeeded"
    )
    with pytest.raises(DomainError) as error:
        create_booking(w.b, start=w.b.start + timedelta(hours=2))
    assert error.value.code == "GPU_QUOTA_REACHED"


def test_confirmed_settings_are_immutable_and_downgrade_cannot_erase_them(publication, coverage):
    w = workspace(publication, coverage)
    assert save(w, pending(w, change(w, max_duration_seconds=7200))).state == "succeeded"
    engine = w.service.sessions.kw["bind"]
    mutations = [update(QuotaSettingsRow).values(revision=99), delete(QuotaSettingsRow)]
    if engine.dialect.name == "postgresql":
        mutations.append(text("TRUNCATE quota_policy_settings"))
    for mutation in mutations:
        with w.service.sessions.begin() as db:
            with pytest.raises(DBAPIError), db.begin_nested():
                db.execute(mutation)
    with pytest.raises(RuntimeError, match="prevent downgrade"):
        command.downgrade(Config("alembic.ini"), "0102")
    assert len(rows(w)["quota_policy_settings"]) == 1


def test_postgres_same_current_updates_have_only_one_winner(publication, coverage):
    w = workspace(publication, coverage)
    if w.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL channel locking")
    proposals = [pending(w, change(w, max_duration_seconds=value)) for value in (7200, 10800)]
    ready = Barrier(2)

    def choose(proposal):
        ready.wait(timeout=5)
        try:
            return save(w, proposal).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(choose, proposals)) == ["CONFLICT", "succeeded"]
    with w.service.sessions() as db:
        assert db.scalar(select(func.count()).select_from(QuotaSettingsRow)) == 1


def test_additive_migration_preserves_nonempty_policy_rows(publication, coverage):
    w = workspace(publication, coverage)

    def fingerprints():
        with w.service.sessions() as db:
            return {
                model.__tablename__: tuple(sorted(db.execute(select(model.id, model.fingerprint))))
                for model in (
                    PolicySourceVersion,
                    PolicySourceApprovalRow,
                    PolicyPublicationRow,
                    PolicyEnforcementRow,
                )
            }

    before = fingerprints()
    command.downgrade(Config("alembic.ini"), "0102")
    assert fingerprints() == before
    command.upgrade(Config("alembic.ini"), "0103")
    assert fingerprints() == before
    assert w.service.read(w.actor, w.service.runtime.name).can_edit


def test_postgres_booking_shared_lock_prevents_mid_transaction_policy_change(publication, coverage):
    w = workspace(publication, coverage)
    if w.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL shared/exclusive channel locking")
    proposal = pending(w, change(w, max_duration_seconds=7200))
    before = rows(w)
    with w.service.sessions.begin() as db:
        ActiveQuotaRepository(db).lock_channel(
            w.service.runtime.namespace.namespace, w.service.runtime.name, shared=True
        )
        with pytest.raises(DomainError) as error:
            save(w, proposal)
        assert error.value.code in {"RETRYABLE_DATABASE_ERROR"}
    assert rows(w) == before


def test_postgres_idle_decision_locks_settings_through_release(publication, coverage):
    w = workspace(publication, coverage)
    if w.service.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL shared/exclusive channel locking")
    assert save(w, pending(w, idle_change(w, IDLE))).state == "succeeded"
    disable = idle_change(w, {"mode": "disabled"})
    proposal = pending(w, disable)
    with w.service.sessions.begin() as db:
        pinned = idle_reclaim_in_transaction(db, w.service.runtime, w.service.clock())
        assert pinned is not None and pinned[0] == disable.expected_current.id
        with pytest.raises(DomainError) as error:
            save(w, proposal)
        assert error.value.code == "RETRYABLE_DATABASE_ERROR"
    assert active_idle(w) == pinned
    assert save(w, pending(w, disable)).state == "succeeded"
    assert active_idle(w) is None
