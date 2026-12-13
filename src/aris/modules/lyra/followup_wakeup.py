"""Audit one scheduling change without resetting failures or pretending work finished."""

from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID, uuid5

from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.core.time import utc


class FollowupWork(Protocol):
    work_id: str
    state: str
    reason: str | None
    updated_at: datetime
    available_at: datetime | None
    failures: int
    after_revision: int


def schedule_source_recheck(
    db: Session,
    row: FollowupWork,
    *,
    phase: Literal["trace_capsule", "empty_trace_position", "pipeline_batch"],
    now: datetime,
    source_fingerprint: str,
    source_updated_at: datetime,
    source_retired_count: int | None = None,
) -> None:
    previous = utc(row.updated_at)
    operation = uuid5(
        UUID(row.work_id),
        phase + ":source-recheck:" + previous.isoformat() + source_fingerprint,
    )
    db.add(
        AuditEntry(
            id=str(operation),
            actor="system:lyra-maintenance",
            action="lyra." + phase + ".dependency_recheck_scheduled",
            target=row.work_id,
            request_id=str(operation),
            recorded_at=now,
            changes={
                "previous_reason": row.reason,
                "previous_updated_at": previous.isoformat(),
                "previous_available_at": utc(row.available_at).isoformat()
                if row.available_at
                else None,
                "failures_preserved": row.failures,
                "after_revision_preserved": row.after_revision,
                "source_fingerprint": source_fingerprint,
                "source_updated_at": utc(source_updated_at).isoformat(),
                "source_retired_count": source_retired_count,
            },
        )
    )
    row.state, row.reason = "ready", None
    row.updated_at = row.available_at = now
