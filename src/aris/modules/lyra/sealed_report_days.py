"""Read exact reporting days and apply audited seals to their retained interval detail."""

from collections import defaultdict
from datetime import datetime
from uuid import UUID

from sqlalchemy.orm import Session

from aris.core.commands.schemas import ActorContext
from aris.core.contracts import DomainError
from aris.modules.lyra.daily_aggregate_schemas import DailyRollup
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.shared_day_revision import SharedDayRevision, revise_shared_day
from aris.modules.lyra.shared_day_seal import SharedDaySealRequest, SharedDaySealService
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.lyra.weekly_from_daily import WeeklySourceDay
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository


def report_day_seal_references_in_transaction(
    db: Session,
    node_id: str,
    original: tuple[WeeklySourceDay, ...],
    *,
    fingerprints: tuple[str, ...] | None = None,
) -> tuple[SharedDaySealRequest, ...]:
    """Internal report maintenance source identifiers, restricted to seven original days."""
    if len(original) != 7 or len({d.snapshot_id for d in original}) != 7:
        raise DomainError("CONFLICT", "Expected seven unique original report sources", 409)
    return SharedDaySealRepository(db).references_for_days(
        node_id,
        {day.snapshot_id: day.snapshot_fingerprint for day in original},
        fingerprints=fingerprints,
    )


def reviewed_report_rollups_in_transaction(
    db: Session,
    node_id: str,
    selected: tuple[WeeklySourceDay, ...],
    references: tuple[SharedDaySealRequest, ...],
    revisions: tuple[SharedDayRevision, ...],
    *,
    reviewed_at: datetime,
) -> tuple[DailyRollup, ...]:
    """Reverify a previously reviewed source using only permanent seals and daily summaries."""
    if len(selected) != 7 or not 1 <= len(revisions) <= 7:
        raise DomainError("CONFLICT", "Invalid reviewed reporting week", 409)
    refs = {r.expected_evidence_fingerprint: r for r in references}
    repo = SharedDaySealRepository(db)
    for day in revisions:
        for fingerprint in day.evidence_fingerprints:
            ref = refs.get(fingerprint)
            if ref is None or (
                ref.source.snapshot_id,
                ref.source.expected_snapshot_fingerprint,
            ) != (day.original.snapshot_id, day.original.snapshot_fingerprint):
                raise DomainError("CONFLICT", "A reviewed shared source is no longer present", 409)
            seal = repo.existing(ref)
            if seal is None or seal.sealed_at > reviewed_at:
                raise DomainError("CONFLICT", "A reviewed seal differs from its saved source", 409)
    ids = tuple(d.snapshot_id for d in selected)
    rollups = DailyUsageRollupRepository(db).get(node_id, ids)
    if len(rollups) != 7 or rollups.keys() != set(ids):
        raise DomainError("CONFLICT", "A reviewed daily summary is missing", 409)
    return tuple(rollups[id] for id in ids)


def sealed_report_days_in_transaction(
    db: Session,
    actor: ActorContext,
    seals: SharedDaySealService,
    *,
    node_id: str,
    configuration_fingerprint: str,
    original: tuple[WeeklySourceDay, ...],
    selected: tuple[WeeklySourceDay, ...],
    as_of: datetime,
    reviewed: tuple[SharedDayRevision, ...] = (),
) -> tuple[tuple[DailyRollup, ...], tuple[SharedDayRevision, ...]]:
    seals.sources.require_shared_review(db, actor, node_id)
    ids = tuple(d.snapshot_id for d in selected)
    originals = {d.snapshot_id: d.snapshot_fingerprint for d in original}
    if (
        len(original) != 7
        or len(originals) != 7
        or len(ids) != 7
        or len(set(ids)) != 7
        or tuple(d.day for d in original) != tuple(d.day for d in selected)
    ):
        raise DomainError("CONFLICT", "Expected the seven originally published reporting days", 409)
    repo = SharedDaySealRepository(db)
    refs = repo.references_for_days(node_id, originals)
    if not refs:
        raise DomainError("NOT_FOUND", "No sealed shared use for this reporting week", 404)
    groups: dict[UUID, list[SharedDaySealRequest]] = defaultdict(list)
    for ref in refs:
        groups[ref.source.snapshot_id].append(ref)
    rollups = DailyUsageRollupRepository(db).get(node_id, ids)
    if set(ids) != rollups.keys():
        raise DomainError("CONFLICT", "A selected daily usage summary is missing", 409)
    revisions = []
    snapshots = UsageWindowRepository(db)
    for old, picked in zip(original, selected, strict=True):
        if old.snapshot_id not in groups:
            continue
        required = tuple(sorted(r.expected_evidence_fingerprint for r in groups[old.snapshot_id]))
        reusable = next(
            (
                day
                for day in reviewed
                if day.node_id == node_id
                and day.original.snapshot_id == old.snapshot_id
                and day.original.snapshot_fingerprint == old.snapshot_fingerprint
                and day.selected == picked
                and day.evidence_fingerprints == required
            ),
            None,
        )
        if reusable is not None:
            for req in groups[old.snapshot_id]:
                if seals.read_in_transaction(db, actor, req).sealed_at > as_of:
                    raise DomainError("CONFLICT", "Shared evidence postdates the report", 409)
            revisions.append(reusable)
            continue
        before = snapshots.get(old.snapshot_id)
        current = (
            before if old.snapshot_id == picked.snapshot_id else snapshots.get(picked.snapshot_id)
        )
        if before is None or current is None:
            raise DomainError("NOT_FOUND", "A revised reporting day is missing", 404)
        if before.window.configuration.fingerprint != configuration_fingerprint:
            raise DomainError("CONFLICT", "Shared evidence uses another reporting method", 409)
        proofs = []
        for req in groups[old.snapshot_id]:
            seal = seals.read_in_transaction(db, actor, req)
            if seal.sealed_at > as_of:
                raise DomainError(
                    "CONFLICT", "Shared evidence was sealed after this read began", 409
                )
            proofs.append(seal.evidence)
        revisions.append(
            revise_shared_day(
                original=before,
                selected=current,
                selected_day=picked,
                rollup=rollups[picked.snapshot_id],
                evidence=tuple(proofs),
            )
        )
    if repo.references_for_days(node_id, originals) != refs:
        raise DomainError("CONFLICT", "Sealed reporting evidence changed during the read", 409)
    seals.sources.require_shared_review(db, actor, node_id)
    return tuple(rollups[id] for id in ids), tuple(revisions)
