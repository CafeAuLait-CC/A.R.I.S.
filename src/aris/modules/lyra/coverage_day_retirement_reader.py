"""Positive original saved-day/source-prefix authority; dates alone authorize nothing."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerRetentionReader
from aris.modules.lyra.coverage_day_retirement_schemas import CoverageDaySeal
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.day_detail_models import DaySnapshotProvenanceRow
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetentionPlan
from aris.modules.lyra.models import UsageWindowSnapshotRow
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository


class ClosedCoverageDayReader:
    def candidates(
        self, db: Session, nodes: tuple[str, ...], before: datetime, after: str | None
    ) -> tuple[UUID, ...]:
        p, w = DaySnapshotProvenanceRow, UsageWindowSnapshotRow
        query = (
            select(p.snapshot_id)
            .join(w, w.id == p.snapshot_id)
            .where(w.node_id.in_(nodes), w.end_at <= before)
        )
        if after is not None:
            query = query.where(p.snapshot_id > after)
        return tuple(UUID(v) for v in db.scalars(query.order_by(p.snapshot_id).limit(2)))

    def original(
        self,
        db: Session,
        snapshot_id: UUID,
        plans: tuple[TraceRetentionPlan, ...],
        before: datetime,
        now: datetime,
    ) -> CoverageDaySeal | None:
        days = DayDetailRepository(db)
        header, detail = days.provenance(snapshot_id), days.completed(snapshot_id)
        if header is None or detail is None or header.consolidated_source is None:
            return None
        parent = RetentionWorkRepository(db).get(detail.request.work_id)
        if (
            parent is None
            or parent.state != "completed"
            or parent.stage != "done"
            or parent.detail.get("proof_day_index") != 7
        ):
            return None
        plan = next((p for p in plans if p.plan_id == parent.request.plan_id), None)
        if (
            plan is None
            or header.configuration.trace != plan.trace
            or header.query.timezone != plan.timezone
            or header.source.query != plan.source
        ):
            return None
        source = header.consolidated_source
        state = CoverageStreamRepository(db).get(source.stream_id)
        if (
            state is None
            or source.stream_fingerprint != state.plan.fingerprint
            or source.position_fingerprint != state.position.fingerprint
        ):
            return None
        if (
            state.plan.configuration != header.configuration
            or state.plan.request.query != header.query
        ):
            return None
        from zoneinfo import ZoneInfo

        query = header.query
        if query != coverage_day_query(
            query.node_id,
            query.start_at.astimezone(ZoneInfo(query.timezone)).date(),
            query.timezone,
        ) or source.stream_id != coverage_day_id(header.configuration.fingerprint, query):
            return None
        position = state.position
        if (
            position.source is None
            or position.requires_rebuild
            or position.covered_until != query.end_at
            or max(state.plan.created_at, position.updated_at) >= before
        ):
            return None
        prefix = SourcePrefixRepository(db).latest(plan.trace, position.source.revision)
        if prefix is None:
            return None
        proof = ClosedLedgerRetentionReader().read_in_transaction(
            db, self._base(plan), work_id=parent.request.id
        )
        if (
            proof is None
            or not proof.receipt.covered_since
            <= query.start_at
            < query.end_at
            <= proof.receipt.sealed_before
            or proof.work_fingerprint != parent.request.fingerprint
        ):
            return None
        draft = CoverageDaySeal.model_construct(
            scope=plan,
            state=state,
            snapshot_id=snapshot_id,
            provenance_fingerprint=header.fingerprint,
            work_id=parent.request.id,
            work_fingerprint=parent.request.fingerprint,
            closed_receipt_fingerprint=proof.receipt.fingerprint,
            source_prefix=prefix.reference(),
            before=before,
            sealed_at=now,
            fingerprint="0" * 64,
        )
        try:
            return CoverageDaySeal.model_validate(
                {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
            )
        except ValueError:
            return None

    @staticmethod
    def _base(plan: TraceRetentionPlan) -> DerivationRetentionPlan:
        return DerivationRetentionPlan.model_validate(plan.model_dump(exclude={"trace"}))

    def verify(self, db: Session, seal: CoverageDaySeal) -> None:
        days = DayDetailRepository(db)
        header, detail = days.provenance(seal.snapshot_id), days.completed(seal.snapshot_id)
        parent = RetentionWorkRepository(db).get(seal.work_id)
        prefix = SourcePrefixRepository(db).get(seal.source_prefix.id)
        proof = ClosedLedgerRetentionReader().read_in_transaction(
            db,
            self._base(seal.scope),
            work_id=seal.work_id,
            expected_receipt_fingerprint=seal.closed_receipt_fingerprint,
        )
        if (
            header is None
            or detail is None
            or header.fingerprint != seal.provenance_fingerprint
            or header.consolidated_source is None
            or header.consolidated_source.stream_id != seal.state.plan.request.id
            or header.consolidated_source.stream_fingerprint != seal.state.plan.fingerprint
            or header.consolidated_source.position_fingerprint != seal.state.position.fingerprint
            or detail.request.work_id != seal.work_id
            or parent is None
            or parent.state != "completed"
            or parent.stage != "done"
            or parent.detail.get("proof_day_index") != 7
            or parent.request.fingerprint != seal.work_fingerprint
            or prefix is None
            or prefix.reference() != seal.source_prefix
            or proof is None
            or proof.work_fingerprint != seal.work_fingerprint
        ):
            raise DomainError("CONFLICT", "Original coverage day authority changed", 409)
        # Always decode genuine stored proof objects; no synthetic position or ID map.
        if canonical_trace(header.configuration.trace) != canonical_trace(seal.scope.trace):
            raise DomainError("CONFLICT", "Original coverage source differs", 409)
