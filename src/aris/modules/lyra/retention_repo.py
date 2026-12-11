"""Read inventories of Lyra's durable dependencies without returning usage details."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import JSON, DateTime, cast, func, literal, or_, select, text, union_all
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.coverage_day_retirement_models import CoverageDayRetirementRow
from aris.modules.lyra.coverage_stream_models import CoverageStreamRow, CoverageStreamStepRow
from aris.modules.lyra.derivation_repo import UsageDerivationRepository
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_schemas import (
    MAX_DERIVATION_INPUT_BYTES,
    UsageDerivationRequest,
    canonical_derivation,
    derivation_fingerprint,
)
from aris.modules.lyra.models import (
    CoverageBuildPlanRow,
    CoverageBuildStepRow,
    SharedDaySealedCellRow,
    StableRecordingLinkRow,
    StableWindowAcceptanceRow,
    StableWindowPlanRow,
    UsageDerivation,
    UsageRecordingJobRow,
    UsageRecordingPlanRow,
    UsageTraceAttestationRow,
    UsageTraceCursorRow,
    UsageTraceRecordRow,
    UsageWindowSnapshotRow,
)
from aris.modules.lyra.trace_consumer_repo import UsageTraceRepository, inconsistent_trace
from aris.modules.lyra.trace_consumer_schemas import UsageTracePosition
from aris.modules.lyra.weekly_report_models import WeeklyReportRow
from aris.modules.lyra.window_schemas import MAX_WINDOW_CELLS


class RecordingRegistrationBusy(DomainError):
    """A live registrar owns the gate; no database operation has failed."""

    def __init__(self) -> None:
        super().__init__("RETRYABLE_DATABASE_ERROR", "Recording registration is active", 503)


class RetentionRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def sealed_cell_keys(self, ids: tuple[UUID, ...]) -> dict[UUID, list[tuple[str, datetime]]]:
        """Read only the immutable PK index for the selected original snapshots."""
        if not 1 <= len(ids) <= 7:
            raise ValueError("Select up to seven original shared days")
        row = SharedDaySealedCellRow
        rows = self.session.execute(
            select(row.snapshot_id, row.gpu_uuid, row.start_at)
            .where(row.snapshot_id.in_(tuple(map(str, ids))))
            .limit(MAX_WINDOW_CELLS * len(ids) + 1)
        )
        result: dict[UUID, list[tuple[str, datetime]]] = {}
        for id, gpu, start in rows:
            values = result.setdefault(UUID(id), [])
            if len(values) == MAX_WINDOW_CELLS:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Shared day index exceeds its source", 503
                )
            values.append((gpu, utc(start)))
        return result

    def pending_coverage_stream_ids(self, node_id: str, limit: int) -> tuple[UUID, ...]:
        """Include missing boundaries for validation while selecting unfinished journals."""
        if not 1 <= limit <= 65:
            raise ValueError("Pending coverage stream inventory requires a bounded limit")
        plans, steps = CoverageStreamRow, CoverageStreamStepRow
        if self.session.get_bind().dialect.name == "postgresql":
            time = func.json_extract_path_text(cast(steps.canonical_step, JSON), "covered_until")
            unfinished = cast(time, DateTime(timezone=True)) < plans.end_at
        else:
            time = func.json_extract(steps.canonical_step, "$.covered_until")
            unfinished = func.julianday(time) < func.julianday(plans.end_at)
        return tuple(
            UUID(id)
            for id in self.session.scalars(
                select(plans.id)
                .outerjoin(steps, steps.id == plans.last_step_id)
                .where(
                    plans.node_id == node_id,
                    ~select(CoverageDayRetirementRow.stream_id)
                    .where(CoverageDayRetirementRow.stream_id == plans.id)
                    .exists(),
                    or_(
                        plans.revision == 0,
                        steps.id.is_(None),
                        steps.stream_id != plans.id,
                        steps.revision != plans.revision,
                        time.is_(None),
                        unfinished,
                    ),
                )
                .order_by(plans.id)
                .limit(limit)
            )
        )

    def cursor_count(self) -> int:
        cursor, history = UsageTraceCursorRow, UsageTraceRecordRow
        detached = self.session.scalar(
            select(history.consumer_id)
            .where(
                ~select(cursor.consumer_id)
                .where(cursor.consumer_id == history.consumer_id)
                .exists()
            )
            .limit(1)
        )
        if detached is not None:
            raise inconsistent_trace()
        return self.session.execute(select(func.count()).select_from(cursor)).scalar_one()

    def positions(self, limit: int) -> tuple[UsageTracePosition, ...]:
        cursor, history = UsageTraceCursorRow, UsageTraceRecordRow
        latest = (
            select(func.max(history.revision))
            .where(history.consumer_id == cursor.consumer_id)
            .correlate(cursor)
            .scalar_subquery()
        )
        rows = self.session.execute(
            select(
                cursor.consumer_id,
                cursor.record_id,
                cursor.revision,
                cursor.after_seq,
                cursor.fingerprint,
                latest.label("latest_revision"),
            )
            .order_by(cursor.consumer_id)
            .limit(limit)
        ).all()
        traces = UsageTraceRepository(self.session)
        positions = []
        for row in rows:
            if row.latest_revision != row.revision:
                raise inconsistent_trace()
            record = traces.get(UUID(row.record_id))
            if record is None:
                raise inconsistent_trace()
            position = record.position
            if (
                position.configuration.consumer_id,
                position.revision,
                position.after_seq,
                position.fingerprint,
            ) != (row.consumer_id, row.revision, row.after_seq, row.fingerprint):
                raise inconsistent_trace()
            positions.append(position)
        return tuple(positions)

    def jobs_by_state(self) -> dict[str, int]:
        row = UsageRecordingJobRow
        return {
            state: count
            for state, count in self.session.execute(
                select(row.state, func.count()).group_by(row.state).order_by(row.state)
            )
        }

    def pending_work_ids(
        self, limit: int, *, stable_limit: int | None = None
    ) -> tuple[tuple[UUID, ...], tuple[UUID, ...], tuple[str, ...], tuple[str, ...]]:
        """Completed work needs no fresh raw reads; every other state remains protected."""
        if not 1 <= limit <= 128:
            raise ValueError("Pending work inventory requires a bounded limit")
        if stable_limit is not None and (
            type(stable_limit) is not int or not 1 <= stable_limit <= 513
        ):
            raise ValueError("Stable source inventory requires a bounded limit")
        jobs, partitions, stable = UsageRecordingJobRow, UsageRecordingPlanRow, StableWindowPlanRow
        accepted, links = StableWindowAcceptanceRow, StableRecordingLinkRow
        sources = (
            ("job", jobs.id, jobs.state != "completed"),
            ("partition", partitions.id, partitions.next_partition < partitions.partition_count),
            ("stable", stable.key, stable.next_window < stable.planned_windows),
            (
                "acceptance",
                accepted.key,
                ~select(links.operation_id).where(links.window_key == accepted.key).exists(),
            ),
        )
        # One statement sees an atomic dispatch as either its pending plan or
        # its newly queued jobs. Separate SELECT snapshots can miss both.
        queries = [
            select(literal(kind).label("kind"), key.label("key"))
            .where(predicate)
            .order_by(key)
            .limit(stable_limit if kind == "stable" and stable_limit is not None else limit)
            .subquery()
            for kind, key, predicate in sources
        ]
        rows = self.session.execute(union_all(*(select(q.c.kind, q.c.key) for q in queries))).all()
        return (
            tuple(UUID(key) for kind, key in rows if kind == "job"),
            tuple(UUID(key) for kind, key in rows if kind == "partition"),
            tuple(key for kind, key in rows if kind == "stable"),
            tuple(key for kind, key in rows if kind == "acceptance"),
        )

    def lock_pending_sources(self, *, shared: bool) -> None:
        if self.session.get_bind().dialect.name != "postgresql":
            return
        # Source-row lock precedes the maintenance gate. A nonblocking exclusive
        # attempt avoids a cycle with a registrar waiting for that source row.
        key = 417185592131185621
        if shared:
            self.session.execute(text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": key})
        elif not self.session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}):
            raise RecordingRegistrationBusy()

    def derivation_source_bounds(
        self, agent_id: str, node_id: str, *, maximum_records: int, maximum_characters: int
    ) -> tuple[int, int, int | None]:
        """Verify bounded original requests; source age never substitutes for references."""
        row = UsageDerivation
        original = UsageDerivationRepository(self.session).request_expression()
        selected = (
            row.agent_id == agent_id,
            row.node_id == node_id,
            ~select(DerivationRetirementRow.derivation_id)
            .where(DerivationRetirementRow.derivation_id == row.id)
            .exists(),
        )
        count, characters = self.session.execute(
            select(func.count(), func.coalesce(func.sum(func.length(original)), 0)).where(*selected)
        ).one()
        if count > maximum_records or characters > maximum_characters:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Derivation retention inventory exceeds its budget", 503
            )
        values = self.session.execute(
            select(
                row.id,
                row.source_count,
                row.identity_revision,
                row.as_of,
                row.request_fingerprint,
                original.label("canonical_request"),
            )
            .where(*selected)
            .order_by(row.id)
            .limit(maximum_records + 1)
        )
        first = None
        reviewed = 0
        consumed = 0
        for record in values:
            reviewed += 1
            raw = record.canonical_request
            consumed += len(raw)
            if reviewed > count or consumed > maximum_characters:
                raise DomainError("RETRYABLE_DATABASE_ERROR", "Derivation inventory changed", 503)
            try:
                if len(raw.encode()) > MAX_DERIVATION_INPUT_BYTES:
                    raise ValueError("Oversized derivation request")
                request = UsageDerivationRequest.model_validate_json(raw)
                if (
                    canonical_derivation(request) != raw
                    or derivation_fingerprint(raw, result=False) != record.request_fingerprint
                    or str(request.id) != record.id
                    or len(request.sources) != record.source_count
                    or request.identity_revision != record.identity_revision
                    or request.as_of != utc(record.as_of)
                    or (request.sources[0].agent_id, request.sources[0].node_id)
                    != (agent_id, node_id)
                ):
                    raise ValueError("Derivation request metadata differs")
            except (ValueError, TypeError, RecursionError):
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Derivation retention sources are inconsistent", 503
                ) from None
            candidate = request.sources[0].expected_seq
            first = candidate if first is None else min(first, candidate)
        if (reviewed, consumed) != (count, characters):
            raise DomainError("RETRYABLE_DATABASE_ERROR", "Derivation inventory changed", 503)
        return reviewed, consumed, first

    def coverage_build_ids(self, node_id: str, limit: int) -> tuple[UUID, ...]:
        row = CoverageBuildPlanRow
        values = self.session.scalars(
            select(row.id).where(row.node_id == node_id).order_by(row.id).limit(limit)
        )
        try:
            return tuple(UUID(value) for value in values)
        except (ValueError, TypeError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Coverage build references are inconsistent", 503
            ) from None

    def saved_coverage_build_count(self, node_id: str, windows: tuple[UUID, ...]) -> int:
        row = UsageWindowSnapshotRow
        return self.session.execute(
            select(func.count())
            .select_from(row)
            .where(row.node_id == node_id, row.id.in_(tuple(str(id) for id in windows)))
        ).scalar_one()

    def evidence_counts(self) -> dict[str, int]:
        tables = {
            "source_attestations": UsageTraceAttestationRow,
            "coverage_build_plans": CoverageBuildPlanRow,
            "coverage_build_steps": CoverageBuildStepRow,
            "saved_windows": UsageWindowSnapshotRow,
            "saved_recorded_weekly_reports": WeeklyReportRow,
        }
        row = (
            self.session.execute(
                select(
                    *(
                        select(func.count()).select_from(table).scalar_subquery().label(name)
                        for name, table in tables.items()
                    )
                )
            )
            .mappings()
            .one()
        )
        return {name: int(row[name]) for name in tables}
