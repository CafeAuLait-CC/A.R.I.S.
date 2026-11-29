"""Finite completed-proof retirement; no daemon, raw-source or ledger deletion."""

from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from itertools import batched
from time import monotonic
from uuid import uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from aris.core.audit import AuditEntry
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.time import utc
from aris.modules.lyra.build_seal_repo import BuildSealRepository, checked_build_seal
from aris.modules.lyra.build_seal_schemas import (
    BuildProofMaintenanceContext,
    BuildProofRetirementReceipt,
    CompletedBuildMaintenanceStatus,
    CompletedBuildSeal,
    RetireBuildProofs,
    SealCompletedBuild,
    SealedBuildProof,
)
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow

ACTION = "lyra.coverage.working_proofs_retired"


class CompletedBuildMaintenance:
    def __init__(
        self, sessions: sessionmaker[Session], *, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.sessions = sessions
        self.clock = clock or (lambda: datetime.now(UTC))

    def inspect(self, request: SealCompletedBuild) -> CompletedBuildMaintenanceStatus:
        """Read the next finite action; existing immutable seals avoid reloading full snapshots."""
        request = SealCompletedBuild.model_validate(request.model_dump(mode="json"))
        deadline = monotonic() + 10
        try:
            with self.sessions() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                transaction_budget(db, 100, 1000, 10000)
                plan = CoverageBuildRepository(db).get(request.plan_id)
                if plan is None:
                    from aris.modules.lyra.coverage_build_schemas import (
                        completed_coverage_window_id,
                    )

                    saved = UsageWindowRepository(db).retained(
                        completed_coverage_window_id(request.plan_id)
                    )
                    if isinstance(saved, StoredUsageWindow):
                        build_id = (
                            saved.consolidation.build_plan_id
                            if saved.consolidation is not None
                            else None
                        )
                        query, fingerprint = saved.window.query, saved.fingerprint
                    elif saved is not None:
                        build_id = (
                            saved.consolidated_source.build_plan_id
                            if saved.consolidated_source is not None
                            else None
                        )
                        query, fingerprint = saved.query, saved.snapshot_fingerprint
                    else:
                        build_id = None
                    if (
                        build_id != request.plan_id
                        or query.end_at > request.before
                        or fingerprint != request.expected_snapshot_fingerprint
                    ):
                        raise DomainError("CONFLICT", "Consolidated day source differs", 409)
                    return CompletedBuildMaintenanceStatus(plan_id=request.plan_id, state="empty")
                if plan is None or plan.request.query.end_at > request.before:
                    raise DomainError(
                        "CONFLICT", "Completed build is outside the selected cutoff", 409
                    )
                fingerprints = UsageWindowRepository(db).node_fingerprints(
                    plan.configuration.trace.node_id, (plan.window_id,)
                )
                if fingerprints.get(plan.window_id) != request.expected_snapshot_fingerprint:
                    raise DomainError("CONFLICT", "Saved build fingerprint differs", 409)
                repo = BuildSealRepository(db)
                seal = repo.get(request.plan_id)
                if seal is None:
                    if plan.target_revision == plan.start_revision:
                        # The existing dependency reader independently verifies empty builds.
                        saved = UsageWindowRepository(db).retained(plan.window_id)
                        window = saved.window if isinstance(saved, StoredUsageWindow) else saved
                        if saved is None or (
                            window is None
                            or window.configuration != plan.configuration
                            or window.source != plan.source
                            or window.ledger != plan.request.ledger
                            or window.identity_revision != plan.identity_revision
                            or window.prefix_checkpoint != plan.request.prefix_checkpoint
                            or window.query != plan.request.query
                        ):
                            raise DomainError("CONFLICT", "Empty saved build differs", 409)
                        return CompletedBuildMaintenanceStatus(
                            plan_id=request.plan_id, state="empty"
                        )
                    return CompletedBuildMaintenanceStatus(
                        plan_id=request.plan_id, state="needs_seal"
                    )
                if (
                    seal.plan_fingerprint != plan.fingerprint
                    or seal.snapshot_id != plan.window_id
                    or seal.snapshot_fingerprint != request.expected_snapshot_fingerprint
                    or seal.node_id != plan.configuration.trace.node_id
                    or (seal.first_revision, seal.through_revision)
                    != (plan.start_revision + 1, plan.target_revision)
                ):
                    raise DomainError("CONFLICT", "Completed build seal binding differs", 409)
                revisions = repo.remaining_revisions(request.plan_id)
                if revisions:
                    first = last = revisions[0]
                    for revision in revisions[1:]:
                        if revision != last + 1:
                            break
                        last = revision
                    if not seal.first_revision <= first <= last <= seal.through_revision:
                        raise DomainError("CONFLICT", "Remaining proof range differs", 409)
                    return CompletedBuildMaintenanceStatus(
                        plan_id=request.plan_id,
                        state="pending",
                        next_batch=RetireBuildProofs(
                            id=uuid5(
                                request.plan_id,
                                f"working-proof-retirement/{seal.fingerprint}/{first}/{last}",
                            ),
                            plan_id=request.plan_id,
                            expected_seal_fingerprint=seal.fingerprint,
                            first_revision=first,
                            through_revision=last,
                        ),
                    )
                for group in batched(seal.proofs, 128):
                    if repo.has_manifest(group):
                        raise DomainError("CONFLICT", "Unpaired working manifests remain", 409)
                    if monotonic() >= deadline:
                        raise DomainError(
                            "RETRYABLE_DATABASE_ERROR", "Build inspection timed out", 503
                        )
                return CompletedBuildMaintenanceStatus(plan_id=request.plan_id, state="complete")
        except DBAPIError as error:
            raise self._failure(error) from None

    def seal(
        self, context: BuildProofMaintenanceContext, request: SealCompletedBuild
    ) -> CompletedBuildSeal:
        context = BuildProofMaintenanceContext.model_validate(context.model_dump(mode="json"))
        request = SealCompletedBuild.model_validate(request.model_dump(mode="json"))
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("Build maintenance clock requires a timezone")
        try:
            local = now.astimezone(ZoneInfo(request.timezone))
        except (ZoneInfoNotFoundError, ValueError):
            raise DomainError("VALIDATION_ERROR", "Unknown retention timezone", 422) from None
        monday = local.date() - timedelta(days=local.weekday())
        boundary = datetime.combine(monday, time.min, local.tzinfo)
        cutoff = request.before.astimezone(local.tzinfo)
        if (
            cutoff > boundary
            or cutoff.weekday() != 0
            or cutoff.timetz().replace(tzinfo=None) != time.min
        ):
            raise DomainError("VALIDATION_ERROR", "Select a closed natural-week cutoff", 422)
        try:
            with self.sessions() as db:
                transaction_budget(db, 1000, 3000, 30000)
                plans = CoverageBuildRepository(db)
                plans.lock(request.plan_id)
                plan = plans.get(request.plan_id)
                if plan is None:
                    raise DomainError("NOT_FOUND", "Coverage build not found", 404)
                saved = UsageWindowRepository(db).retained(plan.window_id)
                if saved is None:
                    raise DomainError("CONFLICT", "Save the completed snapshot first", 409)
                window = saved.window if isinstance(saved, StoredUsageWindow) else saved
                fingerprint = (
                    saved.fingerprint
                    if isinstance(saved, StoredUsageWindow)
                    else saved.snapshot_fingerprint
                )
                if (
                    fingerprint != request.expected_snapshot_fingerprint
                    or window.query != plan.request.query
                    or window.configuration != plan.configuration
                    or window.source != plan.source
                    or window.ledger != plan.request.ledger
                    or window.identity_revision != plan.identity_revision
                    or window.prefix_checkpoint != plan.request.prefix_checkpoint
                    or saved.created_at > now
                    or window.query.end_at > request.before
                ):
                    raise DomainError(
                        "CONFLICT", "Saved build is outside this retention scope", 409
                    )
                existing = checked_build_seal(db, plan, saved)
                if existing is not None:
                    return existing
                if not isinstance(saved, StoredUsageWindow):
                    raise DomainError("CONFLICT", "Retired build has no original proof seal", 409)
                steps = plans.completed_steps(plan)
                if not steps:
                    raise DomainError("CONFLICT", "Empty builds have no working proofs", 409)
                proofs = tuple(
                    SealedBuildProof(
                        manifest_id=step.manifest.id,
                        step_fingerprint=step.fingerprint,
                        manifest_fingerprint=step.manifest.fingerprint,
                    )
                    for step in steps
                )
                if {(p.manifest_id, p.manifest_fingerprint) for p in proofs} != {
                    (p.id, p.fingerprint) for p in saved.request.manifests
                }:
                    raise DomainError("CONFLICT", "Completed proof set differs from snapshot", 409)
                repo = BuildSealRepository(db)
                for group in batched(proofs, 128):
                    if repo.manifests(group) != {
                        str(item.manifest_id): item.manifest_fingerprint for item in group
                    }:
                        raise DomainError("CONFLICT", "Original working proof differs", 409)
                unchecked = CompletedBuildSeal.model_construct(
                    plan_id=request.plan_id,
                    snapshot_id=plan.window_id,
                    node_id=plan.configuration.trace.node_id,
                    plan_fingerprint=plan.fingerprint,
                    snapshot_fingerprint=saved.fingerprint,
                    first_revision=plan.start_revision + 1,
                    proofs=proofs,
                    last_step_at=steps[-1].created_at,
                    sealed_at=utc(now),
                    fingerprint="0" * 64,
                )
                value = CompletedBuildSeal.model_validate(
                    {**unchecked.model_dump(), "fingerprint": unchecked.content_fingerprint()}
                )
                repo.append(value)
                db.add(
                    AuditEntry(
                        id=str(uuid4()),
                        actor=context.actor,
                        action="lyra.coverage.working_proofs_sealed",
                        target=value.node_id,
                        request_id=context.request_id,
                        recorded_at=now,
                        changes={
                            "plan_id": str(value.plan_id),
                            "snapshot_id": str(value.snapshot_id),
                            "seal_fingerprint": value.fingerprint,
                            "steps": len(proofs),
                            "before": request.before.isoformat(),
                            "timezone": request.timezone,
                        },
                    )
                )
                commit_owned_transaction(db)
                return value
        except DBAPIError as error:
            raise self._failure(error) from None

    def retire(
        self, context: BuildProofMaintenanceContext, request: RetireBuildProofs
    ) -> BuildProofRetirementReceipt:
        context = BuildProofMaintenanceContext.model_validate(context.model_dump(mode="json"))
        request = RetireBuildProofs.model_validate(request.model_dump(mode="json"))
        fingerprint = trace_fingerprint("working_proof_retirement", canonical_trace(request))
        try:
            with self.sessions() as db:
                transaction_budget(db, 1000, 3000, 15000)
                plans = CoverageBuildRepository(db)
                plans.lock(request.plan_id)
                plan = plans.get(request.plan_id)
                saved = UsageWindowRepository(db).retained(plan.window_id) if plan else None
                if plan is None or saved is None:
                    raise DomainError("NOT_FOUND", "Saved build is unavailable", 404)
                seal = checked_build_seal(db, plan, saved)
                if (
                    seal is None
                    or seal.fingerprint != request.expected_seal_fingerprint
                    or not seal.first_revision
                    <= request.first_revision
                    <= request.through_revision
                    <= seal.through_revision
                ):
                    raise DomainError("CONFLICT", "Working proofs do not match the seal", 409)
                selected = seal.proofs[
                    request.first_revision - seal.first_revision : request.through_revision
                    - seal.first_revision
                    + 1
                ]
                repo = BuildSealRepository(db)
                steps = repo.steps(
                    request.plan_id, request.first_revision, request.through_revision
                )
                manifests = repo.manifests(selected)
                old = db.get(AuditEntry, str(request.id))
                if old is not None:
                    if (
                        old.actor != context.actor
                        or old.action != ACTION
                        or old.target != seal.node_id
                        or old.changes.get("request_fingerprint") != fingerprint
                        or steps
                        or manifests
                    ):
                        raise DomainError(
                            "CONFLICT", "Retirement operation has different state", 409
                        )
                    return self._receipt(request, duplicate=True)
                if steps != {
                    revision: (str(proof.manifest_id), proof.step_fingerprint)
                    for revision, proof in enumerate(selected, request.first_revision)
                } or manifests != {
                    str(proof.manifest_id): proof.manifest_fingerprint for proof in selected
                }:
                    raise DomainError("CONFLICT", "Working proof batch is incomplete", 409)
                repo.remove(seal, request.first_revision, request.through_revision)
                db.add(
                    AuditEntry(
                        id=str(request.id),
                        actor=context.actor,
                        action=ACTION,
                        target=seal.node_id,
                        request_id=context.request_id,
                        recorded_at=self.clock(),
                        changes={
                            "plan_id": str(seal.plan_id),
                            "seal_fingerprint": seal.fingerprint,
                            "request_fingerprint": fingerprint,
                            "first_revision": request.first_revision,
                            "through_revision": request.through_revision,
                            "steps": len(selected),
                            "manifests": len(selected),
                        },
                    )
                )
                commit_owned_transaction(db)
                return self._receipt(request, duplicate=False)
        except DBAPIError as error:
            raise self._failure(error) from None

    @staticmethod
    def _receipt(request: RetireBuildProofs, *, duplicate: bool) -> BuildProofRetirementReceipt:
        count = request.through_revision - request.first_revision + 1
        return BuildProofRetirementReceipt(
            **request.model_dump(exclude={"expected_seal_fingerprint"}),
            retired_steps=count,
            retired_manifests=count,
            duplicate=duplicate,
        )

    @staticmethod
    def _failure(error: DBAPIError) -> DomainError:
        foreign_key = getattr(error.orig, "sqlstate", None) == "23503" or (
            getattr(error.orig, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_FOREIGNKEY"
        )
        return DomainError(
            "CONFLICT" if foreign_key else database_failure(error),
            "Working proofs remain referenced or unavailable",
            409 if foreign_key else 503,
        )
