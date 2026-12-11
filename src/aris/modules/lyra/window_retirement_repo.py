"""Read exact retained historical summaries and their original metadata bindings."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.build_seal_repo import BuildSealRepository, check_seal_binding
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.daily_aggregate_schemas import source_summary_fingerprint
from aris.modules.lyra.daily_rollup_repo import DailyUsageRollupRepository
from aris.modules.lyra.models import UsageWindowSnapshotRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.week_retention_work_models import WeekRetentionWorkRow
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository
from aris.modules.lyra.window_retirement_models import (
    WindowDetailRetirementRow,
    WindowDetailRetirementWorkRow,
)
from aris.modules.lyra.window_retirement_schemas import WindowDetailRetirement, window_tombstone
from aris.modules.lyra.window_snapshot_schemas import CaptureUsageWindow, WindowManifestSelection


def inconsistent_retired_window() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Retained historical window is inconsistent", 503)


class WindowDetailRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, id: UUID) -> WindowDetailRetirement | None:
        cap, original = WindowDetailRetirementRow, UsageWindowSnapshotRow
        row = self.db.execute(
            select(
                cap,
                WeekRetentionWorkRow,
                WindowDetailRetirementWorkRow.scope_fingerprint,
                *original.__table__.c,
            )
            .select_from(cap)
            .join(original, original.id == cap.snapshot_id)
            .outerjoin(WeekRetentionWorkRow, WeekRetentionWorkRow.id == cap.work_id)
            .outerjoin(
                WindowDetailRetirementWorkRow, WindowDetailRetirementWorkRow.work_id == cap.work_id
            )
            .where(cap.snapshot_id == str(id))
            .execution_options(populate_existing=True)
        ).one_or_none()
        if row is None:
            return None
        saved, fields = row[0], row._mapping
        try:
            if len(saved.canonical_receipt.encode()) > 73728:
                raise ValueError("Retired window metadata exceeds its budget")
            value = WindowDetailRetirement.model_validate_json(saved.canonical_receipt)
            header = value.provenance
            if (
                canonical_trace(value) != saved.canonical_receipt
                or window_tombstone(value) != saved.canonical_tombstone
                or (
                    str(value.id),
                    str(header.snapshot_id),
                    str(value.work_id),
                    str(value.build_plan_id),
                    value.fingerprint,
                    value.retired_at,
                )
                != (
                    saved.id,
                    saved.snapshot_id,
                    saved.work_id,
                    saved.build_plan_id,
                    saved.fingerprint,
                    utc(saved.retired_at),
                )
                or (
                    str(header.snapshot_id),
                    str(header.event_id),
                    header.query.node_id,
                    None,
                    header.query.start_at,
                    header.query.end_at,
                    header.created_at,
                    header.snapshot_fingerprint,
                    saved.canonical_tombstone,
                )
                != tuple(
                    utc(fields[key]) if key in {"start_at", "end_at", "created_at"} else fields[key]
                    for key in (
                        "id",
                        "event_id",
                        "node_id",
                        "owner_id",
                        "start_at",
                        "end_at",
                        "created_at",
                        "fingerprint",
                        "canonical_snapshot",
                    )
                )
            ):
                raise ValueError("Historical window metadata changed")
            summary = (
                DailyUsageRollupRepository(self.db)
                .get(header.query.node_id, (header.snapshot_id,))
                .get(header.snapshot_id)
            )
            seal = BuildSealRepository(self.db).get(value.build_plan_id)
            build = CoverageBuildRepository(self.db).get(value.build_plan_id)
            work = RetentionWorkRepository.decode(row[1]) if row[1] is not None else None
            if (
                summary is None
                or source_summary_fingerprint(summary) != value.rollup_fingerprint
                or summary.snapshot_fingerprint != header.snapshot_fingerprint
                or summary.query != header.query
                or summary.grain != "day"
                or summary.detail_scope != "node"
                or (
                    summary.coverage,
                    summary.source_prefix_complete,
                    summary.recorded_microseconds,
                    summary.verified_usage_microseconds,
                    summary.total_usage_microseconds,
                )
                != (
                    header.coverage,
                    header.source_prefix_complete,
                    header.recorded_microseconds,
                    header.verified_usage_microseconds,
                    header.total_usage_microseconds,
                )
                or seal is None
                or seal.fingerprint != value.build_seal_fingerprint
                or seal.snapshot_id != header.snapshot_id
                or seal.snapshot_fingerprint != header.snapshot_fingerprint
                or build is None
                or check_seal_binding(build, header, seal) is None
                or header.query != build.request.query
                or header.configuration != build.configuration
                or header.source != build.source
                or header.ledger != build.request.ledger
                or header.identity_revision != build.identity_revision
                or header.prefix_checkpoint != build.request.prefix_checkpoint
                or work is None
                or work.state != "completed"
                or work.stage != "done"
                or work.request.fingerprint != value.work_fingerprint
                or work.request.plan_id != value.plan.plan_id
                or work.request.definition_fingerprint != value.plan.definition_fingerprint
                or work.request.source != value.plan.source
                or work.request.week != value.week
                or work.request.report_fingerprint != value.report_fingerprint
                or work.updated_at != value.parent_completed_at
                or row.scope_fingerprint != value.plan.fingerprint
            ):
                raise ValueError("Retained original summary or parent source differs")
            original_request = CaptureUsageWindow(
                id=header.snapshot_id,
                query=build.request.query,
                expected_configuration_fingerprint=build.configuration.fingerprint,
                expected_source_fingerprint=build.source.fingerprint,
                ledger=build.request.ledger,
                prefix_checkpoint=build.request.prefix_checkpoint,
                manifests=tuple(
                    WindowManifestSelection(
                        id=proof.manifest_id, fingerprint=proof.manifest_fingerprint
                    )
                    for proof in seal.proofs
                ),
            )
            if header.request_fingerprint != trace_fingerprint(
                "window_snapshot_request", canonical_trace(original_request)
            ):
                raise ValueError("Retained original request binding differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent_retired_window() from None

    def append(self, value: WindowDetailRetirement) -> None:
        self.db.add(
            WindowDetailRetirementRow(
                snapshot_id=str(value.provenance.snapshot_id),
                build_plan_id=str(value.build_plan_id),
                id=str(value.id),
                work_id=str(value.work_id),
                fingerprint=value.fingerprint,
                canonical_receipt=canonical_trace(value),
                canonical_tombstone=window_tombstone(value),
                retired_at=value.retired_at,
            )
        )
        self.db.flush()
        if self.get(value.provenance.snapshot_id) != value:
            raise inconsistent_retired_window()
