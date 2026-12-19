"""Bounded consolidated reads; never query raw packets or original ledger entries."""

from uuid import UUID

from sqlalchemy import func, select, true
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.coverage_day_retirement_repo import (
    CoverageDayRetirementRepository,
    expired_coverage_day,
)
from aris.modules.lyra.coverage_fragment import CoverageFragmentSource, StoredCoverageFragment
from aris.modules.lyra.coverage_fragment_models import CoverageFragmentRow
from aris.modules.lyra.coverage_stream_models import CoverageStreamStepRow
from aris.modules.lyra.coverage_stream_schemas import (
    CoverageStreamState,
    StoredCoverageStreamStep,
    StreamFragmentReference,
    initial_stream_position,
)
from aris.modules.lyra.models import UsageWindowSnapshotRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace

MAX_CURRENT_JOURNAL_STEPS = 4096
MAX_CURRENT_JOURNAL_BYTES = 32 * 1024 * 1024


def inconsistent() -> DomainError:
    return DomainError(
        "DEPENDENCY_UNAVAILABLE", "Consolidated coverage journal is inconsistent", 503
    )


class CurrentPeriodCoverageRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def check_snapshot_budget(self, ids: tuple[UUID, ...]) -> None:
        if not ids:
            return
        row = UsageWindowSnapshotRow
        size = self.db.scalar(
            select(func.coalesce(func.sum(func.length(row.canonical_snapshot)), 0)).where(
                row.id.in_(tuple(str(id) for id in ids))
            )
        )
        if size is None or size * 4 > MAX_CURRENT_JOURNAL_BYTES:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current day snapshots exceed their read budget", 503
            )

    @staticmethod
    def _fragment(row: RowMapping) -> StoredCoverageFragment | None:
        if row["capture_id"] is None:
            return None
        value = StoredCoverageFragment.model_validate_json(row["capture_canonical_fragment"])
        fragment = value.fragment
        if canonical_trace(value) != row["capture_canonical_fragment"] or (
            str(value.request.id),
            str(value.event_id),
            fragment.configuration.trace.consumer_id,
            fragment.query.node_id,
            fragment.configuration.fingerprint,
            fragment.source.revision,
            fragment.ledger.revision,
            fragment.query.start_at,
            fragment.query.end_at,
            value.created_at,
            value.fingerprint,
        ) != (
            row["capture_id"],
            row["capture_event_id"],
            row["capture_consumer_id"],
            row["capture_node_id"],
            row["capture_configuration_fingerprint"],
            row["capture_source_revision"],
            row["capture_ledger_revision"],
            utc(row["capture_start_at"]),
            utc(row["capture_end_at"]),
            utc(row["capture_created_at"]),
            row["capture_fingerprint"],
        ):
            raise ValueError("Captured fragment metadata differs")
        return value

    def fragments(self, state: CoverageStreamState) -> tuple[StoredCoverageFragment, ...]:
        if CoverageDayRetirementRepository(self.db).seal(state.plan.request.id) is not None:
            raise expired_coverage_day()
        step, capture = CoverageStreamStepRow.__table__, CoverageFragmentRow.__table__
        if self.db.get_bind().dialect.name == "postgresql":
            # Read only each selected step's primary-key reference. A plain
            # join can hash/scan the entire lifetime fragment table instead.
            referenced = (
                select(*capture.c)
                .where(capture.c.id == step.c.fragment_id)
                .correlate(step)
                .limit(1)
                .lateral("referenced_fragment")
            )
            joined = step.outerjoin(referenced, true())
            columns = referenced.c
        else:
            joined = step.outerjoin(capture, capture.c.id == step.c.fragment_id)
            columns = capture.c
        clauses = (
            step.c.stream_id == str(state.plan.request.id),
            step.c.revision <= state.position.revision,
        )
        count, size = self.db.execute(
            select(
                func.count(),
                func.coalesce(
                    func.sum(
                        func.length(step.c.canonical_step)
                        + func.coalesce(func.length(columns.canonical_fragment), 0)
                    ),
                    0,
                ),
            )
            .select_from(joined)
            .where(*clauses)
        ).one()
        # Four UTF-8 bytes per character is a conservative upper bound before
        # fetching any body. A bounded query must not first allocate all bodies.
        if (
            count != state.position.revision
            or count > MAX_CURRENT_JOURNAL_STEPS
            or size * 4 > MAX_CURRENT_JOURNAL_BYTES
        ):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current coverage journal exceeds its read budget", 503
            )
        rows = self.db.execute(
            select(*step.c, *(column.label("capture_" + column.name) for column in columns))
            .select_from(joined)
            .where(*clauses)
            .order_by(step.c.revision)
        ).mappings()
        position = initial_stream_position(state.plan)
        fragments = []
        try:
            for row in rows:
                value = StoredCoverageStreamStep.model_validate_json(row["canonical_step"])
                if (
                    canonical_trace(value) != row["canonical_step"]
                    or value.before != position
                    or value.source.configuration_fingerprint
                    != state.plan.configuration.trace.fingerprint
                    or value.source.consumer_id != state.plan.configuration.trace.consumer_id
                ) or (
                    str(value.request.id),
                    str(value.request.stream_id),
                    str(value.event_id),
                    value.before.revision + 1,
                    str(value.fragment.id) if value.fragment else None,
                    value.created_at,
                    value.fingerprint,
                ) != (
                    row["id"],
                    row["stream_id"],
                    row["event_id"],
                    row["revision"],
                    row["fragment_id"],
                    utc(row["created_at"]),
                    row["fingerprint"],
                ):
                    raise ValueError("Captured source step metadata or predecessor differs")
                fragment = self._fragment(row)
                if (value.fragment is None) != (fragment is None) or (
                    fragment is not None
                    and (
                        StreamFragmentReference.of(fragment) != value.fragment
                        or fragment.fragment.configuration != state.plan.configuration
                        or fragment.fragment.source != CoverageFragmentSource.of(value.source)
                    )
                ):
                    raise ValueError("Captured fragment differs from its journal step")
                if fragment is not None:
                    fragments.append(fragment)
                position = value.position()
            if position != state.position:
                raise ValueError("Captured journal does not reach its selected head")
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent() from None
        return tuple(fragments)
