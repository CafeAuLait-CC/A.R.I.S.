"""Original sealed coverage proofs, never absence alone or a reconstructed source position."""

from datetime import datetime
from uuid import UUID

from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aris.modules.lyra.build_seal_repo import BuildSealRepository, checked_build_seal
from aris.modules.lyra.build_seal_schemas import CompletedBuildSeal
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import StoredCoverageBuild, StoredCoverageBuildStep
from aris.modules.lyra.coverage_repo import ProcessingCoverageRepository
from aris.modules.lyra.models import (
    CompletedBuildSealRow,
    CoverageBuildStepRow,
    UsageCoverageManifestRow,
    UsageWindowSnapshotRow,
)
from aris.modules.lyra.trace_attestation_repo import TraceAttestationRepository
from aris.modules.lyra.trace_attestation_schemas import StoredTraceAttestation
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import WindowManifestSelection


class ClosedCoverageBuild(IntervalContract):
    plan: StoredCoverageBuild
    seal: CompletedBuildSeal

    @property
    def fingerprint(self) -> str:
        return trace_fingerprint("closed_coverage_core_proofs", canonical_trace(self))


class CoverageLogStep(IntervalContract):
    revision: int = Field(ge=1, strict=True)
    event_id: UUID
    created_at: datetime


class ClosedCoverageLogReader:
    def discovery_epoch(
        self, db: Session, nodes: tuple[str, ...], before: datetime
    ) -> tuple[str, ...]:
        seal, window = CompletedBuildSealRow, UsageWindowSnapshotRow
        old = (
            select(seal.plan_id)
            .join(window, window.id == seal.snapshot_id)
            .where(seal.node_id.in_(nodes), window.end_at <= before)
        )
        row = db.execute(
            select(
                select(func.count())
                .select_from(seal)
                .where(seal.plan_id.in_(old))
                .scalar_subquery(),
                select(func.max(seal.sealed_at)).where(seal.plan_id.in_(old)).scalar_subquery(),
                select(func.count())
                .select_from(CoverageBuildStepRow)
                .where(CoverageBuildStepRow.plan_id.in_(old))
                .scalar_subquery(),
                select(func.count())
                .select_from(UsageCoverageManifestRow)
                .where(
                    UsageCoverageManifestRow.node_id.in_(nodes),
                    UsageCoverageManifestRow.end_at <= before,
                )
                .scalar_subquery(),
            )
        ).one()
        return tuple(str(v) for v in row)

    def candidates(
        self, db: Session, nodes: tuple[str, ...], before: datetime, after: str | None
    ) -> tuple[UUID, ...]:
        seal, window = CompletedBuildSealRow, UsageWindowSnapshotRow
        query = (
            select(seal.plan_id)
            .join(window, window.id == seal.snapshot_id)
            .where(seal.node_id.in_(nodes), window.end_at <= before)
        )
        if after is not None:
            query = query.where(seal.plan_id > after)
        return tuple(UUID(v) for v in db.scalars(query.order_by(seal.plan_id).limit(2)))

    def read_in_transaction(
        self,
        db: Session,
        id: UUID,
        before: datetime,
        *,
        lock: bool = False,
        revisions: tuple[int, ...] = (),
    ) -> ClosedCoverageBuild | None:
        builds = CoverageBuildRepository(db)
        if lock:
            builds.lock(id)
        plan = builds.get(id)
        if plan is None or plan.request.query.end_at > before:
            return None
        saved = UsageWindowRepository(db).retained(plan.window_id)
        if saved is None:
            return None
        seal = checked_build_seal(db, plan, saved)
        if seal is None or max(plan.created_at, seal.last_step_at) >= before:
            return None
        if lock:
            if not 1 <= len(revisions) <= 32 or any(
                not seal.first_revision <= r <= seal.through_revision for r in revisions
            ):
                raise ValueError("Coverage manifest locked page differs from the original seal")
            ProcessingCoverageRepository(db).lock_many(
                tuple(seal.proofs[r - seal.first_revision].manifest_id for r in revisions)
            )
        if BuildSealRepository(db).remaining_revisions(id):
            return None
        if (
            db.scalar(
                select(UsageCoverageManifestRow.id)
                .where(
                    UsageCoverageManifestRow.id.in_(tuple(str(p.manifest_id) for p in seal.proofs))
                )
                .limit(1)
            )
            is not None
        ):
            return None
        return ClosedCoverageBuild(plan=plan, seal=seal)

    def sources_in_transaction(
        self, db: Session, fact: ClosedCoverageBuild, revisions: tuple[int, ...]
    ) -> dict[int, StoredTraceAttestation]:
        if (
            not 1 <= len(revisions) <= 32
            or len(set(revisions)) != len(revisions)
            or any(
                not fact.seal.first_revision <= r <= fact.seal.through_revision for r in revisions
            )
        ):
            raise ValueError("Coverage source log proof page is bounded")
        values = TraceAttestationRepository(db).at_revisions(
            fact.plan.configuration.trace.consumer_id, revisions
        )
        return {
            r: p
            for r, p in values.items()
            if p.configuration_fingerprint == fact.plan.configuration.trace.fingerprint
            and p.created_at <= fact.plan.read_at
        }

    @staticmethod
    def matches(
        fact: ClosedCoverageBuild, source: StoredTraceAttestation, step: CoverageLogStep
    ) -> bool:
        offset = step.revision - fact.seal.first_revision
        if not 0 <= offset < len(fact.seal.proofs) or source.revision != step.revision:
            return False
        proof = fact.seal.proofs[offset]
        try:
            StoredCoverageBuildStep(
                plan_id=fact.plan.request.id,
                plan_fingerprint=fact.plan.fingerprint,
                revision=step.revision,
                previous_fingerprint=fact.seal.proofs[offset - 1].step_fingerprint
                if offset
                else None,
                attestation_id=source.request.id,
                attestation_fingerprint=source.fingerprint,
                first_seq=source.first_seq,
                last_seq=source.last_seq,
                manifest=WindowManifestSelection(
                    id=proof.manifest_id, fingerprint=proof.manifest_fingerprint
                ),
                event_id=step.event_id,
                created_at=step.created_at,
                fingerprint=proof.step_fingerprint,
            )
        except (ValueError, TypeError):
            return False
        return True
