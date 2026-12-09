"""Normal original Core pairs leave with the exact Lyra leaves in one transaction."""

from collections.abc import Callable
from uuid import UUID, uuid5

from sqlalchemy.orm import Session

from aris.apps.composition.derived_log_retention import registered_progress_consumers
from aris.core.child_log_schemas import ChildLogFact, ChildLogGroup, ChildLogPolicy
from aris.core.child_log_service import ChildLogMaintenance
from aris.core.contracts import DomainError
from aris.core.progress_log_schemas import ProgressLogScope
from aris.modules.lyra.coverage_day_retirement_schemas import CoverageDaySeal
from aris.modules.lyra.coverage_fragment import StoredCoverageFragment
from aris.modules.lyra.coverage_stream_schemas import StoredCoverageStreamStep

STEP = "lyra.usage.coverage_stream_advanced"
FRAGMENT = "lyra.usage.coverage_fragment_captured"
CREATED = "lyra.usage.coverage_stream_created"
STEP_POLICY = ChildLogPolicy(
    primary_type=STEP,
    parent_types=(FRAGMENT, CREATED),
    context_fingerprint="94" * 32,
    version_receipts=False,
)
FRAGMENT_POLICY = ChildLogPolicy(
    primary_type=FRAGMENT,
    parent_types=(CREATED,),
    context_fingerprint="95" * 32,
    version_receipts=False,
)


class CoverageDayLogExpiry:
    def __init__(self) -> None:
        self.steps = ChildLogMaintenance(STEP_POLICY, registered_progress_consumers)
        self.fragments = ChildLogMaintenance(FRAGMENT_POLICY, registered_progress_consumers)

    @staticmethod
    def scope(seal: CoverageDaySeal, policy: ChildLogPolicy) -> ProgressLogScope:
        return ProgressLogScope(
            id=uuid5(seal.state.plan.request.id, seal.fingerprint + policy.fingerprint),
            policy_fingerprint=policy.fingerprint,
            aggregate_id=seal.state.plan.request.query.node_id,
            through_version=1,
            before=seal.before,
            source_evidence_fingerprint=seal.fingerprint,
        )

    def __call__(
        self,
        db: Session,
        seal: CoverageDaySeal,
        steps: tuple[StoredCoverageStreamStep, ...],
        fragments: dict[UUID, StoredCoverageFragment],
        delete: Callable[[], None],
    ) -> None:
        a, b = self.scope(seal, STEP_POLICY), self.scope(seal, FRAGMENT_POLICY)
        ids = (str(seal.state.plan.request.id), *(str(s.request.id) for s in steps))
        first, rejected = self.steps.facts(db, a, ids=ids)
        second, rejected_b = self.fragments.facts(db, b, ids=ids)
        if set(ids) & (rejected | rejected_b):
            raise DomainError(
                "RETAINED_SOURCE_DEPENDENCY", "Normal coverage pairs are ambiguous", 503
            )
        by_event = {f.event.event_id: f for f in first}
        capture_by_event = {f.event.event_id: f for f in second}
        parent = by_event.get(seal.state.plan.event_id)
        plan = seal.state.plan
        if (
            parent is None
            or not self._normal(parent, CREATED, str(plan.request.id), plan.created_at)
            or parent.event.payload
            != {
                "stream_id": str(plan.request.id),
                "node_id": plan.request.query.node_id,
                "fingerprint": plan.fingerprint,
                "quota_usage_available": False,
            }
        ):
            raise DomainError(
                "RETAINED_SOURCE_DEPENDENCY", "Original stream parent is unavailable", 503
            )
        ga, gb = [], []
        for step in steps:
            fact = by_event.get(step.event_id)
            capture = fragments.get(step.fragment.id) if step.fragment else None
            cf = capture_by_event.get(capture.event_id) if capture else None
            if (
                fact is None
                or not self._normal(fact, STEP, str(step.request.id), step.created_at)
                or fact.event.payload
                != {
                    "stream_id": str(plan.request.id),
                    "revision": step.before.revision + 1,
                    "fingerprint": step.fingerprint,
                    "quota_usage_available": False,
                }
            ):
                raise DomainError(
                    "RETAINED_SOURCE_DEPENDENCY", "Original stream event is unavailable", 503
                )
            if type(fact.event.payload.get("revision")) is not int:
                raise DomainError(
                    "RETAINED_SOURCE_DEPENDENCY", "Original stream revision is not exact", 503
                )
            parents: tuple[ChildLogFact, ...] = (parent,)
            if capture is not None:
                if (
                    cf is None
                    or not self._normal(cf, FRAGMENT, str(capture.request.id), capture.created_at)
                    or cf.event.payload
                    != {
                        "fragment_id": str(capture.request.id),
                        "node_id": plan.request.query.node_id,
                        "fingerprint": capture.fingerprint,
                        "locally_complete": capture.fragment.locally_complete,
                        "quota_usage_available": False,
                    }
                ):
                    raise DomainError(
                        "RETAINED_SOURCE_DEPENDENCY", "Original fragment event is unavailable", 503
                    )
                if type(cf.event.payload.get("locally_complete")) is not bool:
                    raise DomainError(
                        "RETAINED_SOURCE_DEPENDENCY", "Original fragment boolean differs", 503
                    )
                parents = (parent, cf)
                gb.append(ChildLogGroup(primary=cf, parents=(parent,)))
            ga.append(ChildLogGroup(primary=fact, parents=parents))
        groups_a, groups_b = tuple(ga), tuple(gb)
        if self.steps.removable_groups(db, groups_a) != groups_a or (
            groups_b and self.fragments.removable_groups(db, groups_b) != groups_b
        ):
            raise DomainError(
                "RETAINED_SOURCE_DEPENDENCY", "Coverage records have live Core dependents", 503
            )
        delete()
        # Step phase locks fragment parents first; phase2 reuses those Outbox/event locks.
        if self.steps.expire(db, a, groups_a) != len(groups_a):
            raise DomainError("CONFLICT", "Coverage step receipt differs", 409)
        if groups_b and self.fragments.expire(db, b, groups_b) != len(groups_b):
            raise DomainError("CONFLICT", "Coverage fragment receipt differs", 409)

    @staticmethod
    def _normal(fact: ChildLogFact, kind: str, target: str, at: object) -> bool:
        e = fact.event
        return (
            e.event_type == kind
            and e.event_version == 1
            and e.aggregate_type
            == ("usage_coverage_fragment" if kind == FRAGMENT else "usage_coverage_stream")
            and e.aggregate_id == target
            and e.aggregate_version == 1
            and str(e.causation_id) == target
            and e.actor == "system:lyra"
            and e.occurred_at == e.recorded_at == at
            and e.payload.get("quota_usage_available") is False
        )
