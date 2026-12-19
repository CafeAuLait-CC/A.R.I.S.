"""Drop only old, settled presentation copies; original Core notices and audits remain."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from aris.core.audit import AuditEntry
from aris.plugins.subscription_models import ReadSubscriptionRow
from aris.plugins.subscription_repo import ReadSubscriptionRepository
from aris.plugins.subscription_schemas import SILENT_RESULTS

if TYPE_CHECKING:
    from aris.plugins.subscription_service import ReadSubscriptionService


def retire_subscription_history(
    db: Session, parent: ReadSubscriptionRow, service: "ReadSubscriptionService", now: datetime
) -> int:
    """Caller already owns the parent/owner lock. Keep thirty days and at least 32 runs."""
    repo = ReadSubscriptionRepository(db, parent.namespace)
    rows = repo.prunable_history(parent, now - timedelta(days=30))
    if not rows:
        return 0
    states = service.notifications.delivery_states_in_transaction(
        db,
        tuple(UUID(row.notice_event_id) for row in rows if row.notice_event_id),
        UUID(parent.owner_id),
    )
    removed = []
    for row in rows:
        if row.notice_event_id is not None:
            state = states.get(UUID(row.notice_event_id))
            if row.reason in SILENT_RESULTS and state is None:
                # A saved no-send result deliberately has no delivery. Validate its binding
                # before distinguishing it from a missing receipt for a real notification.
                service.result(row, parent)
            elif state not in ("delivered", "failed"):
                continue
        removed.append(row.id)
        db.delete(row)
    if removed:
        db.add(
            AuditEntry(
                id=str(uuid4()),
                actor="system:read-subscription",
                action="plugin.read_subscription.history_retired",
                target=parent.id,
                request_id="read-subscription-" + parent.id,
                recorded_at=now,
                changes={"run_ids": removed, "kept_days": 30, "kept_recent": 32},
            )
        )
    return len(removed)
