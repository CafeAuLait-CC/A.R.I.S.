"""Nonresident positions use the same checks and separate persistent progress."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from aris.modules.lyra.followup_wakeup_repo import FollowupWakeupRepository
from aris.modules.lyra.trace_capsule_repo import EmptyTracePositionRepository
from aris.modules.lyra.trace_capsule_schemas import TraceCapsuleHeader, retire_empty_trace_position
from aris.modules.lyra.trace_capsule_service import TraceCapsuleDetailMaintenance
from aris.modules.lyra.trace_retirement_schemas import TraceRetirement


class EmptyTracePositionMaintenance(TraceCapsuleDetailMaintenance):
    repository = EmptyTracePositionRepository

    def _selected_detail(self, value: TraceRetirement) -> bool:
        return not super()._selected_detail(value)

    def _header(
        self, value: TraceRetirement, fingerprint: str, now: datetime
    ) -> TraceCapsuleHeader:
        return retire_empty_trace_position(
            value, closed_receipt_fingerprint=fingerprint, retired_at=now
        )

    def _wakeup_ids(self, db: Session, now: datetime) -> tuple[UUID, ...]:
        return FollowupWakeupRepository(db).empty_capsules_after_boundary(tuple(self.plans), now)

    def _wakeup_phase(self) -> Literal["empty_trace_position"]:
        return "empty_trace_position"
