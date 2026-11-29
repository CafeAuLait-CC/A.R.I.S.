"""Public maintenance operation for an authorized owner of an unfinished day target."""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.build_abandonment_schemas import (
    AbandonCoverageBuild,
    AbandonedCoverageBuild,
    BuildAbandonmentContext,
)
from aris.modules.lyra.build_lifecycle_repo import BuildLifecycleRepository
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import (
    StoredCoverageBuild,
    completed_coverage_window_id,
)
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository


def can_abandon_coverage_build_in_transaction(db: Session, request: AbandonCoverageBuild) -> bool:
    """A read preview only; execution locks and rechecks this target again."""
    request = AbandonCoverageBuild.model_validate(request.model_dump(mode="json"))
    plan = CoverageBuildRepository(db).get(request.plan_id)
    if plan is not None and (
        plan.request.query != request.query
        or plan.configuration.fingerprint != request.configuration_fingerprint
        or plan.source.query != request.source
    ):
        raise DomainError("CONFLICT", "Build has a different fixed target", 409)
    return (
        BuildLifecycleRepository(db).abandoned(request.plan_id) is None
        and UsageWindowRepository(db).retained(completed_coverage_window_id(request.plan_id))
        is None
    )


def checked_abandoned_build_in_transaction(
    db: Session, plan: StoredCoverageBuild
) -> AbandonedCoverageBuild | None:
    value = BuildLifecycleRepository(db).abandoned(plan.request.id)
    last = CoverageBuildRepository(db).latest(plan.request.id) if value is not None else None
    if value is not None and (
        value.plan_fingerprint != plan.fingerprint
        or value.request.query != plan.request.query
        or value.request.source != plan.source.query
        or value.request.configuration_fingerprint != plan.configuration.fingerprint
        or UsageWindowRepository(db).retained(plan.window_id) is not None
        or value.last_revision != (last.revision if last is not None else None)
        or value.last_step_fingerprint != (last.fingerprint if last is not None else None)
    ):
        raise DomainError("CONFLICT", "Abandoned build source differs", 409)
    return value


def abandon_coverage_build_in_transaction(
    db: Session, context: BuildAbandonmentContext, request: AbandonCoverageBuild, *, now: datetime
) -> AbandonedCoverageBuild:
    """Caller authorizes the exact target; this service owns build queries and state."""
    context = BuildAbandonmentContext.model_validate(context.model_dump(mode="json"))
    request = AbandonCoverageBuild.model_validate(request.model_dump(mode="json"))
    if now.utcoffset() is None or request.query.end_at > now:
        raise DomainError("CONFLICT", "Only a closed unfinished target can be stopped", 409)
    repo, lifecycle = CoverageBuildRepository(db), BuildLifecycleRepository(db)
    repo.lock(request.plan_id)
    prior = lifecycle.lock(request.plan_id)
    if prior is not None:
        if prior.request != request:
            raise DomainError("CONFLICT", "Stopped build has a different target", 409)
        return prior
    plan = repo.get(request.plan_id)
    if plan is not None and (
        plan.request.query != request.query
        or plan.configuration.fingerprint != request.configuration_fingerprint
        or plan.source.query != request.source
    ):
        raise DomainError("CONFLICT", "Build has a different fixed target", 409)
    if (
        UsageWindowRepository(db).retained(completed_coverage_window_id(request.plan_id))
        is not None
    ):
        raise DomainError("CONFLICT", "A saved day cannot be abandoned", 409)
    last = repo.latest(request.plan_id) if plan is not None else None
    if last is not None and (
        plan is None
        or last.plan_fingerprint != plan.fingerprint
        or last.revision > plan.target_revision
    ):
        raise DomainError("CONFLICT", "Build progress has a different target", 409)
    draft = AbandonedCoverageBuild.model_construct(
        request=request,
        context=context,
        abandoned_at=now.astimezone(UTC),
        plan_fingerprint=plan.fingerprint if plan is not None else None,
        last_revision=last.revision if last is not None else None,
        last_step_fingerprint=last.fingerprint if last is not None else None,
        fingerprint="0" * 64,
    )
    receipt = AbandonedCoverageBuild.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )
    lifecycle.append_abandonment(receipt)
    return receipt
