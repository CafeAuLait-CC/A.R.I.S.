"""One primary-key-bounded inventory of already registered follow-up tasks."""

from typing import Any
from uuid import UUID

from sqlalchemy import literal, select, union_all
from sqlalchemy.orm import Session

from aris.modules.lyra.acceptance_retirement_models import AcceptanceRetirementWorkRow
from aris.modules.lyra.closed_ledger_models import ClosedLedgerWorkRow
from aris.modules.lyra.daily_aggregate_models import DailyAggregateWorkRow
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementWorkRow
from aris.modules.lyra.empty_position_models import EmptyTracePositionWorkRow
from aris.modules.lyra.entry_retirement_models import LedgerEntryRetirementWorkRow
from aris.modules.lyra.operation_retirement_models import LedgerOperationRetirementWorkRow
from aris.modules.lyra.pipeline_retirement_models import PipelineRetirementWorkRow
from aris.modules.lyra.segment_retirement_models import SegmentSetRetirementWorkRow
from aris.modules.lyra.trace_capsule_models import TraceCapsuleWorkRow
from aris.modules.lyra.trace_retirement_models import TraceRetirementWorkRow


class RetentionProgressRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def saved_tasks(self, ids: tuple[UUID, ...]) -> tuple[Any, ...]:
        if not 1 <= len(ids) <= 8 or len(set(ids)) != len(ids):
            raise ValueError("Maintenance status requires one to eight distinct parent weeks")
        groups = (
            ("usage_details", DerivationRetirementWorkRow),
            ("usage_details", AcceptanceRetirementWorkRow),
            ("usage_details", LedgerEntryRetirementWorkRow),
            ("usage_details", LedgerOperationRetirementWorkRow),
            ("usage_details", DailyAggregateWorkRow),
            ("usage_details", ClosedLedgerWorkRow),
            ("sampling_analysis", TraceRetirementWorkRow),
            ("sampling_analysis", SegmentSetRetirementWorkRow),
            ("processing_details", TraceCapsuleWorkRow),
            ("processing_details", PipelineRetirementWorkRow),
            ("processing_details", EmptyTracePositionWorkRow),
        )
        keys = tuple(map(str, ids))
        query = union_all(
            *(
                select(
                    model.work_id,
                    literal(group).label("group"),
                    model.state,
                    model.updated_at,
                    model.available_at,
                ).where(model.work_id.in_(keys))
                for group, model in groups
            )
        )
        return tuple(self.db.execute(query.limit(89)).mappings())
