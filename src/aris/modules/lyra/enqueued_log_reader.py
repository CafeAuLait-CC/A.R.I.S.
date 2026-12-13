"""Positive original stable-layout identity and closed-source facts for normal dispatch logs."""

import json
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.closed_ledger_reader import ClosedLedgerPrefixProof
from aris.modules.lyra.derived_log_reader import ClosedDerivedLogReader, ClosedDerivedLogReference
from aris.modules.lyra.derived_log_repo import StableLogClosureRepository
from aris.modules.lyra.progress_log_gates import progress_source_gates
from aris.modules.lyra.residency_layout import StableResidencyLayoutMethod
from aris.modules.lyra.stable_window_recording_schemas import RecordAcceptedStableWindow
from aris.modules.lyra.trace_consumer_schemas import trace_fingerprint
from aris.modules.lyra.trace_retirement_repo import TraceRetirementRepository
from aris.modules.lyra.trace_retirement_schemas import TraceRetentionPlan
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.week_retention_work_repo import RetentionWorkRepository


class StablePlanSourceReference(IntervalContract):
    version: int = Field(ge=1, strict=True)
    transition: Literal["observed", "dispatched"]
    record_id: UUID
    recorded_at: AwareDatetime


class ClosedEnqueuedLayoutReference(IntervalContract):
    layout_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    run_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_record_ids: tuple[UUID, ...] = Field(min_length=1, max_length=2048)
    acceptances: tuple[ClosedDerivedLogReference, ...] = Field(min_length=1, max_length=2048)
    plan_sources: tuple[StablePlanSourceReference, ...] = Field(min_length=1, max_length=8192)


def original_layout_key(
    plan: TraceRetentionPlan, method: StableResidencyLayoutMethod, run_id: str
) -> str:
    # Exactly the original producer identity, without constructing a fake
    # observed-window DTO or reconstructing an expired run/position.
    return trace_fingerprint(
        "stable_residency_layout",
        json.dumps(
            {
                "consumer_id": plan.trace.consumer_id,
                "trace_configuration": plan.trace.fingerprint,
                "run_id": run_id,
                "method": method.fingerprint,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )


class ClosedEnqueuedLogReader(ClosedDerivedLogReader):
    def __init__(
        self, plans: tuple[TraceRetentionPlan, ...], method: StableResidencyLayoutMethod
    ) -> None:
        super().__init__(plans)
        self.method = StableResidencyLayoutMethod.model_validate(method.model_dump())

    def disposed_layouts_in_transaction(
        self,
        db: Session,
        proof: ClosedLedgerPrefixProof,
        references: tuple[ClosedEnqueuedLayoutReference, ...],
    ) -> frozenset[str]:
        if not 1 <= len(references) <= 32 or len({r.layout_key for r in references}) != len(
            references
        ):
            raise ValueError("Enqueued closure requires one to32 original layouts")
        plan = self.plans.get(proof.plan.plan_id)
        if plan is None:
            return frozenset()
        valid = tuple(
            r
            for r in references
            if r.layout_key == original_layout_key(plan, self.method, r.run_id)
        )
        if not valid:
            return frozenset()
        accepted = {a.window_key: a for r in valid for a in r.acceptances}
        if len(accepted) != sum(len(r.acceptances) for r in valid):
            raise ValueError("A source window cannot belong to multiple original layouts")
        sources = tuple(sorted({id for r in valid for id in r.source_record_ids}, key=str))
        if len(accepted) > 2048 or len(sources) > 2048:
            raise DomainError(
                "USAGE_SOURCE_TOO_LARGE", "Stable source facts exceed their budget", 503
            )
        requests = {
            key: RecordAcceptedStableWindow(
                key=key, expected_acceptance_fingerprint=a.acceptance_fingerprint
            )
            for key, a in accepted.items()
        }
        valid = tuple(
            r
            for r in valid
            if len({a.window_key for a in r.acceptances}) == len(r.acceptances)
            and all(
                requests[a.window_key].derivation_id == a.derivation_id
                and a.source_record_id in r.source_record_ids
                for a in r.acceptances
            )
        )
        if not valid:
            return frozenset()
        repo = StableLogClosureRepository(db)
        # A real dispatch takes the layout gate before operation/derivation/node.
        # Lock every operation before taking node, including shared anchors.
        with progress_source_gates():
            repo.lock_layouts(tuple(r.layout_key for r in valid))
            repo.lock(
                plan.source.node_id,
                tuple(sorted({v.operation_id for v in requests.values()}, key=str)),
                tuple(sorted({v.derivation_id for v in requests.values()}, key=str)),
            )
        current = self.proof_in_transaction(db, plan, proof.receipt.work_id)
        if current is None or current.fingerprint != proof.fingerprint:
            raise DomainError("PROGRESS_PREFIX_CHANGED", "Stable source prefix advanced", 409)
        source_refs = {}
        for offset in range(0, len(sources), 128):
            source_refs.update(
                TraceRetirementRepository(db).references(sources[offset : offset + 128])
            )
        works: dict[UUID, ClosedLedgerPrefixProof | None] = {current.receipt.work_id: current}
        for source in source_refs.values():
            if source.work_id in works:
                continue
            parent = RetentionWorkRepository(db).get(source.work_id)
            configured = self.plans.get(parent.request.plan_id) if parent is not None else None
            works[source.work_id] = (
                self.proof_in_transaction(db, configured, source.work_id) if configured else None
            )
        good_sources = set()
        for id, ref in source_refs.items():
            old = works.get(ref.work_id)
            if old is not None and (
                old.boundary.fingerprint == proof.boundary.fingerprint
                and old.plan.source == proof.plan.source
                and old.plan.timezone == proof.plan.timezone
                and old.receipt.sealed_before <= proof.receipt.sealed_before
                and ref.source.configuration == self.plans[old.plan.plan_id].trace
            ):
                good_sources.add(id)
        derives, operations, windows = repo.retained(
            tuple(str(v.derivation_id) for v in requests.values()),
            tuple(str(v.operation_id) for v in requests.values()),
            tuple(accepted),
        )
        retained = repo.retained_layouts(tuple(r.layout_key for r in valid))

        def ordered_sources(reference: ClosedEnqueuedLayoutReference) -> bool:
            if set(reference.source_record_ids) != (
                {p.record_id for p in reference.plan_sources}
                | {a.source_record_id for a in reference.acceptances}
            ):
                return False
            prior = None
            for version, step in enumerate(reference.plan_sources, start=1):
                source = source_refs.get(step.record_id)
                if (
                    step.version != version
                    or source is None
                    or step.record_id not in good_sources
                    or source.source.recorded_at > step.recorded_at
                ):
                    return False
                if step.transition == "observed":
                    if prior is not None and source.source.revision <= prior.source.revision:
                        return False
                elif prior is None or step.record_id != prior.source.record_id:
                    return False
                prior = source
            return True

        return frozenset(
            r.layout_key
            for r in valid
            if r.layout_key not in retained
            and set(r.source_record_ids) <= good_sources
            and ordered_sources(r)
            and all(
                str(a.derivation_id) not in derives
                and str(requests[a.window_key].operation_id) not in operations
                and a.window_key not in windows
                for a in r.acceptances
            )
        )
