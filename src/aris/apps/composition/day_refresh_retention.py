"""Exact embedded historical refreshes and their normal Core pairs leave atomically."""

from collections.abc import Callable
from itertools import batched
from uuid import uuid5

from sqlalchemy.orm import Session

from aris.apps.composition.coverage_day_retention import CREATED, FRAGMENT, CoverageDayLogExpiry
from aris.apps.composition.derived_log_retention import registered_progress_consumers
from aris.core.child_log_schemas import ChildLogGroup, ChildLogPolicy
from aris.core.child_log_service import ChildLogMaintenance
from aris.core.contracts import DomainError
from aris.core.progress_log_schemas import ProgressLogScope
from aris.modules.lyra.day_detail_schemas import DayDetailRetirementReceipt
from aris.modules.lyra.window_snapshot_schemas import StoredUsageWindow

POLICY = ChildLogPolicy(
    primary_type=FRAGMENT,
    parent_types=(CREATED,),
    context_fingerprint="99" * 32,
    version_receipts=False,
)


class DayRefreshLogExpiry:
    def __init__(self) -> None:
        self.logs = ChildLogMaintenance(POLICY, registered_progress_consumers)

    def __call__(
        self,
        db: Session,
        saved: StoredUsageWindow,
        receipt: DayDetailRetirementReceipt,
        delete: Callable[[], None],
    ) -> None:
        evidence = saved.consolidation
        if (
            evidence is None
            or not evidence.refreshes
            or (
                receipt.request.snapshot_id != saved.request.id
                or receipt.request.expected_snapshot_fingerprint != saved.fingerprint
            )
        ):
            raise DomainError("CONFLICT", "Refresh retirement requires its original report", 409)
        scope = ProgressLogScope(
            id=uuid5(receipt.request.id, POLICY.fingerprint),
            policy_fingerprint=POLICY.fingerprint,
            aggregate_id=saved.window.query.node_id,
            through_version=1,
            before=receipt.retired_at,
            source_evidence_fingerprint=receipt.fingerprint,
        )
        plan = evidence.stream.plan
        ids = (str(plan.request.id), *(str(row.request.id) for row in evidence.refreshes))
        facts, rejected = self.logs.facts(db, scope, ids=ids)
        by_event = {fact.event.event_id: fact for fact in facts}
        parent = by_event.get(plan.event_id)
        if (
            set(ids) & rejected
            or parent is None
            or not CoverageDayLogExpiry._normal(
                parent, CREATED, str(plan.request.id), plan.created_at
            )
            or parent.event.payload
            != {
                "stream_id": str(plan.request.id),
                "node_id": saved.window.query.node_id,
                "fingerprint": plan.fingerprint,
                "quota_usage_available": False,
            }
        ):
            raise DomainError("RETAINED_SOURCE_DEPENDENCY", "Original refresh parent differs", 503)
        groups = []
        for row in evidence.refreshes:
            fact = by_event.get(row.event_id)
            if (
                fact is None
                or not CoverageDayLogExpiry._normal(
                    fact, FRAGMENT, str(row.request.id), row.created_at
                )
                or fact.event.payload
                != {
                    "fragment_id": str(row.request.id),
                    "node_id": saved.window.query.node_id,
                    "fingerprint": row.fingerprint,
                    "locally_complete": row.fragment.locally_complete,
                    "quota_usage_available": False,
                }
                or type(fact.event.payload.get("locally_complete")) is not bool
            ):
                raise DomainError(
                    "RETAINED_SOURCE_DEPENDENCY", "Original refresh event differs", 503
                )
            groups.append(ChildLogGroup(primary=fact, parents=(parent,)))
        pages = tuple(tuple(page) for page in batched(groups, 32))
        if any(self.logs.removable_groups(db, page) != page for page in pages):
            raise DomainError(
                "RETAINED_SOURCE_DEPENDENCY", "Refresh records have live consumers", 503
            )
        delete()
        for page in pages:
            if self.logs.expire(db, scope, page) != len(page):
                raise DomainError("CONFLICT", "Refresh retirement receipt differs", 409)
