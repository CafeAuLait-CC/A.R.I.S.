"""Lyra-owned bounded seal and working-proof queries."""

from collections.abc import Iterator
from typing import cast
from uuid import UUID

from sqlalchemy import Table, bindparam, delete, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.build_seal_schemas import (
    CompletedBuildSeal,
    SealedBuildProof,
    pack_build_proofs,
    unpack_build_proofs,
)
from aris.modules.lyra.coverage_build_repo import BUILD_READ_BATCH
from aris.modules.lyra.coverage_build_schemas import StoredCoverageBuild
from aris.modules.lyra.day_provenance import DaySnapshotProvenance, selected_manifests_fingerprint
from aris.modules.lyra.models import (
    CompletedBuildSealRow,
    CoverageBuildStepRow,
    UsageCoverageManifestRow,
)
from aris.modules.lyra.window_provenance import (
    WindowSnapshotProvenance,
    selected_window_manifests_fingerprint,
)
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow, WindowManifestSelection


def inconsistent_seal() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Completed build seal is inconsistent", 503)


class BuildSealRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def snapshot_references(self, node_id: str, ids: tuple[UUID, ...]) -> set[UUID]:
        row = CompletedBuildSealRow
        return {
            UUID(id)
            for id in self.session.scalars(
                select(row.snapshot_id).where(
                    row.node_id == node_id, row.snapshot_id.in_(tuple(str(id) for id in ids))
                )
            )
        }

    def get(self, plan_id: UUID) -> CompletedBuildSeal | None:
        row = self.session.get(CompletedBuildSealRow, str(plan_id))
        return self._decode(row) if row is not None else None

    def for_plans(self, ids: tuple[UUID, ...]) -> Iterator[CompletedBuildSeal | None]:
        if not ids:
            return
        if len(ids) > BUILD_READ_BATCH or len(set(ids)) != len(ids):
            raise ValueError("Build seal reads require a bounded set of distinct plans")
        statement = select(CompletedBuildSealRow).where(
            CompletedBuildSealRow.plan_id.in_([str(id) for id in ids])
        )
        rows = {row.plan_id: row for row in self.session.scalars(statement)}
        # Each packed seal can contain 4096 proofs. Decode just the current plan.
        for id in ids:
            row = rows.get(str(id))
            yield self._decode(row) if row is not None else None

    @staticmethod
    def _decode(row: CompletedBuildSealRow) -> CompletedBuildSeal:
        try:
            value = CompletedBuildSeal(
                plan_id=row.plan_id,
                snapshot_id=row.snapshot_id,
                node_id=row.node_id,
                plan_fingerprint=row.plan_fingerprint,
                snapshot_fingerprint=row.snapshot_fingerprint,
                first_revision=row.first_revision,
                proofs=unpack_build_proofs(row.packed_proofs),
                last_step_at=utc(row.last_step_at),
                sealed_at=utc(row.sealed_at),
                fingerprint=row.fingerprint,
            )
            if value.through_revision != row.through_revision or row.manifest_ids != [
                str(item.manifest_id) for item in value.proofs
            ]:
                raise ValueError("Seal index differs")
            return value
        except (ValueError, TypeError):
            raise inconsistent_seal() from None

    def for_manifest(self, id: UUID) -> CompletedBuildSeal | None:
        row = CompletedBuildSealRow
        if self.session.get_bind().dialect.name == "postgresql":
            condition = row.manifest_ids.op("@>")(
                bindparam("selected_manifest", [str(id)], type_=JSONB)
            )
            ids = tuple(self.session.scalars(select(row.plan_id).where(condition).limit(2)))
        else:
            ids = tuple(
                self.session.scalars(
                    text(
                        "SELECT s.plan_id FROM usage_completed_build_seals s "
                        "WHERE EXISTS(SELECT 1 FROM json_each(s.manifest_ids) m "
                        "WHERE m.value=:id) LIMIT 2"
                    ),
                    {"id": str(id)},
                )
            )
        if not ids:
            return None
        if len(ids) != 1:
            raise inconsistent_seal()
        seal = self.get(UUID(ids[0]))
        if seal is None or id not in {p.manifest_id for p in seal.proofs}:
            raise inconsistent_seal()
        return seal

    def for_snapshot(self, snapshot_id: UUID) -> CompletedBuildSeal | None:
        id = self.session.scalar(
            select(CompletedBuildSealRow.plan_id).where(
                CompletedBuildSealRow.snapshot_id == str(snapshot_id)
            )
        )
        return self.get(UUID(id)) if id is not None else None

    def append(self, value: CompletedBuildSeal) -> None:
        self.session.add(
            CompletedBuildSealRow(
                plan_id=str(value.plan_id),
                snapshot_id=str(value.snapshot_id),
                node_id=value.node_id,
                plan_fingerprint=value.plan_fingerprint,
                snapshot_fingerprint=value.snapshot_fingerprint,
                first_revision=value.first_revision,
                through_revision=value.through_revision,
                packed_proofs=pack_build_proofs(value.proofs),
                manifest_ids=[str(item.manifest_id) for item in value.proofs],
                last_step_at=value.last_step_at,
                sealed_at=value.sealed_at,
                fingerprint=value.fingerprint,
            )
        )

    def manifests(self, proofs: tuple[SealedBuildProof, ...]) -> dict[str, str]:
        if not 1 <= len(proofs) <= 128:
            raise ValueError("Manifest lookup requires a bounded seal slice")
        row = UsageCoverageManifestRow
        return {
            id: fingerprint
            for id, fingerprint in self.session.execute(
                select(row.id, row.fingerprint)
                .where(row.id.in_([str(item.manifest_id) for item in proofs]))
                .order_by(row.id)
                .with_for_update()
            )
        }

    def steps(self, plan_id: UUID, first: int, last: int) -> dict[int, tuple[str, str]]:
        if not 1 <= last - first + 1 <= 128:
            raise ValueError("Step lookup requires a bounded seal slice")
        row = CoverageBuildStepRow
        return {
            revision: (id, fingerprint)
            for revision, id, fingerprint in self.session.execute(
                select(row.revision, row.manifest_id, row.fingerprint)
                .where(row.plan_id == str(plan_id), row.revision.between(first, last))
                .order_by(row.revision)
                .with_for_update()
            )
        }

    def remaining_revisions(self, plan_id: UUID) -> tuple[int, ...]:
        row = CoverageBuildStepRow
        return tuple(
            self.session.scalars(
                select(row.revision)
                .where(row.plan_id == str(plan_id))
                .order_by(row.revision)
                .limit(128)
            )
        )

    def has_manifest(self, proofs: tuple[SealedBuildProof, ...]) -> bool:
        if not 1 <= len(proofs) <= 128:
            raise ValueError("Manifest presence requires a bounded seal slice")
        row = UsageCoverageManifestRow
        return (
            self.session.scalar(
                select(row.id)
                .where(row.id.in_(tuple(str(proof.manifest_id) for proof in proofs)))
                .limit(1)
            )
            is not None
        )

    def remove(self, seal: CompletedBuildSeal, first: int, last: int) -> None:
        step = cast(Table, CoverageBuildStepRow.__table__)
        removed = self.session.scalars(
            delete(step)
            .where(step.c.plan_id == str(seal.plan_id), step.c.revision.between(first, last))
            .returning(step.c.revision)
        ).all()
        proofs = seal.proofs[first - seal.first_revision : last - seal.first_revision + 1]
        ids = sorted(str(proof.manifest_id) for proof in proofs)
        manifest = cast(Table, UsageCoverageManifestRow.__table__)
        removed_ids = self.session.scalars(
            delete(manifest).where(manifest.c.id.in_(ids)).returning(manifest.c.id)
        ).all()
        if sorted(removed) != list(range(first, last + 1)) or sorted(removed_ids) != ids:
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Working proof retirement changed", 503)


def checked_build_seal(
    session: Session,
    plan: StoredCoverageBuild,
    saved: StoredUsageWindow | DaySnapshotProvenance | WindowSnapshotProvenance,
) -> CompletedBuildSeal | None:
    seal = BuildSealRepository(session).get(plan.request.id)
    return check_seal_binding(plan, saved, seal)


def check_seal_binding(
    plan: StoredCoverageBuild,
    saved: StoredUsageWindow | DaySnapshotProvenance | WindowSnapshotProvenance,
    seal: CompletedBuildSeal | None,
) -> CompletedBuildSeal | None:
    fingerprint = (
        saved.fingerprint if isinstance(saved, StoredUsageWindow) else saved.snapshot_fingerprint
    )
    manifests_match = True
    if seal is not None:
        if isinstance(saved, StoredUsageWindow):
            manifests_match = {(p.manifest_id, p.manifest_fingerprint) for p in seal.proofs} == {
                (manifest.id, manifest.fingerprint) for manifest in saved.request.manifests
            }
        else:
            manifests_match = saved.selected_manifests_fingerprint == (
                selected_window_manifests_fingerprint
                if isinstance(saved, WindowSnapshotProvenance)
                else selected_manifests_fingerprint
            )(
                tuple(
                    WindowManifestSelection(id=p.manifest_id, fingerprint=p.manifest_fingerprint)
                    for p in seal.proofs
                )
            )
    if seal is not None and (
        (
            seal.plan_id,
            seal.plan_fingerprint,
            seal.node_id,
            seal.snapshot_id,
            seal.snapshot_fingerprint,
            seal.first_revision,
            seal.through_revision,
        )
        != (
            plan.request.id,
            plan.fingerprint,
            plan.configuration.trace.node_id,
            plan.window_id,
            fingerprint,
            plan.start_revision + 1,
            plan.target_revision,
        )
        or not manifests_match
    ):
        raise inconsistent_seal()
    return seal
