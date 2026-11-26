"""A bounded incremental capture journal, not a complete usage or admission result."""

from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.coverage_fragment import StoredCoverageFragment
from aris.modules.lyra.coverage_schemas import ProcessingCoverageConfiguration
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.source_prefix_schemas import SourcePrefixReference
from aris.modules.lyra.trace_attestation_schemas import StoredTraceAttestation
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import UsageWindowQuery

MAX_STREAM_PLAN_BYTES = 32768
MAX_STREAM_STEP_BYTES = 131072


def stream_fingerprint(kind: str, value: IntervalContract) -> str:
    return trace_fingerprint(kind, canonical_trace(value, exclude={"fingerprint"}))


class CreateCoverageStream(IntervalContract):
    id: UUID
    query: UsageWindowQuery
    expected_configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    prefix_checkpoint: SourcePrefixReference | None = None

    @model_validator(mode="after")
    def bounded(self) -> "CreateCoverageStream":
        if self.query.owner_id is not None or self.query.end_at - self.query.start_at > timedelta(
            hours=26
        ):
            raise ValueError("Incremental coverage requires a bounded all-owner day window")
        return self


class StoredCoverageStream(IntervalContract):
    request: CreateCoverageStream
    configuration: ProcessingCoverageConfiguration
    event_id: UUID
    created_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def bound_plan(self) -> "StoredCoverageStream":
        query, config, prefix = (
            self.request.query,
            self.configuration,
            self.request.prefix_checkpoint,
        )
        if (
            config.method != "indexed_sampled_residency_edges"
            or self.request.expected_configuration_fingerprint != config.fingerprint
            or query.node_id != config.trace.node_id
            or query.start_at > self.created_at
            or (
                prefix is not None
                and (
                    prefix.configuration_fingerprint != config.trace.fingerprint
                    or prefix.last_seq < config.trace.initial_after_seq
                    or prefix.created_at > self.created_at
                    or (
                        prefix.max_observed_at is not None
                        and prefix.max_observed_at >= query.start_at
                    )
                )
            )
            or self.fingerprint != stream_fingerprint("coverage_stream", self)
            or len(canonical_trace(self).encode()) > MAX_STREAM_PLAN_BYTES
        ):
            raise ValueError("Coverage stream differs from its explicit configuration and prefix")
        return self


class StreamSourceCursor(IntervalContract):
    revision: int = Field(ge=1, strict=True)
    last_seq: int = Field(ge=1, strict=True)
    id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @classmethod
    def of(cls, proof: StoredTraceAttestation) -> "StreamSourceCursor":
        return cls(
            revision=proof.revision,
            last_seq=proof.last_seq,
            id=proof.request.id,
            fingerprint=proof.fingerprint,
        )


class StreamStepReference(IntervalContract):
    id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class CoverageStreamPosition(IntervalContract):
    assessment_scope: Literal["incremental_source_window_progress"] = (
        "incremental_source_window_progress"
    )
    quota_usage_available: Literal[False] = False
    source_prefix_complete: Literal[False] = False
    stream_id: UUID
    stream_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(ge=0, strict=True)
    last_step: StreamStepReference | None
    source: StreamSourceCursor | None
    max_observed_at: AwareDatetime | None
    covered_until: AwareDatetime
    has_unknown: bool = Field(strict=True)
    requires_rebuild: bool = Field(strict=True)
    updated_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def bound_position(self) -> "CoverageStreamPosition":
        if (
            (self.revision == 0) != (self.last_step is None)
            or self.covered_until > self.updated_at
            or (self.max_observed_at is not None and self.max_observed_at > self.updated_at)
            or self.fingerprint != stream_fingerprint("coverage_stream_position", self)
        ):
            raise ValueError("Coverage stream progress differs from its journal head")
        return self


class CoverageStreamState(IntervalContract):
    plan: StoredCoverageStream
    position: CoverageStreamPosition

    @model_validator(mode="after")
    def one_stream(self) -> "CoverageStreamState":
        plan, position = self.plan, self.position
        if (
            position.stream_id != plan.request.id
            or position.stream_fingerprint != plan.fingerprint
            or not plan.request.query.start_at
            <= position.covered_until
            <= plan.request.query.end_at
            or position.updated_at < plan.created_at
        ):
            raise ValueError("Coverage progress belongs to a different bounded stream")
        return self


def initial_stream_position(plan: StoredCoverageStream) -> CoverageStreamPosition:
    prefix = plan.request.prefix_checkpoint
    source = (
        None
        if prefix is None
        else StreamSourceCursor(
            revision=prefix.through_revision,
            last_seq=prefix.last_seq,
            id=prefix.attestation_id,
            fingerprint=prefix.attestation_fingerprint,
        )
    )
    draft = CoverageStreamPosition.model_construct(
        stream_id=plan.request.id,
        stream_fingerprint=plan.fingerprint,
        revision=0,
        last_step=None,
        source=source,
        max_observed_at=prefix.max_observed_at if prefix else None,
        covered_until=plan.request.query.start_at,
        has_unknown=False,
        requires_rebuild=False,
        updated_at=plan.created_at,
        fingerprint="0" * 64,
    )
    return CoverageStreamPosition.model_validate(
        {
            **draft.model_dump(mode="json"),
            "fingerprint": stream_fingerprint("coverage_stream_position", draft),
        }
    )


class AdvanceCoverageStream(IntervalContract):
    id: UUID
    stream_id: UUID
    expected_stream_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_revision: int = Field(ge=0, strict=True)
    expected_position_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class StreamFragmentReference(IntervalContract):
    id: UUID
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_id: UUID
    start_at: AwareDatetime
    end_at: AwareDatetime
    locally_complete: bool = Field(strict=True)
    ledger: UsageLedgerHead

    @classmethod
    def of(cls, value: StoredCoverageFragment) -> "StreamFragmentReference":
        fragment = value.fragment
        return cls(
            id=value.request.id,
            fingerprint=value.fingerprint,
            source_id=fragment.source.id,
            start_at=fragment.query.start_at,
            end_at=fragment.query.end_at,
            locally_complete=fragment.locally_complete,
            ledger=fragment.ledger,
        )


class StoredCoverageStreamStep(IntervalContract):
    request: AdvanceCoverageStream
    before: CoverageStreamPosition
    source: StoredTraceAttestation
    fragment: StreamFragmentReference | None
    covered_until: AwareDatetime
    max_observed_at: AwareDatetime | None
    requires_rebuild: bool = Field(strict=True)
    event_id: UUID
    created_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def contiguous(self) -> "StoredCoverageStreamStep":
        request, before, source, fragment = self.request, self.before, self.source, self.fragment
        previous = before.source
        if (
            (
                request.stream_id,
                request.expected_stream_fingerprint,
                request.expected_revision,
                request.expected_position_fingerprint,
            )
            != (before.stream_id, before.stream_fingerprint, before.revision, before.fingerprint)
            or source.revision != (previous.revision + 1 if previous else 1)
            or source.previous_id != (previous.id if previous else None)
            or source.previous_fingerprint != (previous.fingerprint if previous else None)
            or (previous is not None and source.first_seq != previous.last_seq + 1)
            or not before.covered_until <= self.covered_until <= self.created_at
            or self.created_at < max(before.updated_at, source.created_at)
            or (self.max_observed_at is not None and self.max_observed_at > self.created_at)
            or (
                before.max_observed_at is not None
                and (self.max_observed_at is None or self.max_observed_at < before.max_observed_at)
            )
            or (source.telemetry_count > 0 and self.max_observed_at is None)
            or ((fragment is None) != (self.covered_until == before.covered_until))
            or (
                fragment is not None
                and (
                    fragment.source_id != source.request.id
                    or (fragment.start_at, fragment.end_at)
                    != (before.covered_until, self.covered_until)
                )
            )
            or (before.requires_rebuild and not self.requires_rebuild)
            or self.fingerprint != stream_fingerprint("coverage_stream_step", self)
            or len(canonical_trace(self).encode()) > MAX_STREAM_STEP_BYTES
        ):
            raise ValueError("Coverage stream step is discontinuous or changes an earlier boundary")
        return self

    def position(self) -> CoverageStreamPosition:
        draft = CoverageStreamPosition.model_construct(
            stream_id=self.before.stream_id,
            stream_fingerprint=self.before.stream_fingerprint,
            revision=self.before.revision + 1,
            last_step=StreamStepReference(id=self.request.id, fingerprint=self.fingerprint),
            source=StreamSourceCursor.of(self.source),
            max_observed_at=self.max_observed_at,
            covered_until=self.covered_until,
            has_unknown=self.before.has_unknown
            or (self.fragment is not None and not self.fragment.locally_complete),
            requires_rebuild=self.requires_rebuild,
            updated_at=self.created_at,
            fingerprint="0" * 64,
        )
        return CoverageStreamPosition.model_validate(
            {
                **draft.model_dump(mode="json"),
                "fingerprint": stream_fingerprint("coverage_stream_position", draft),
            }
        )


class CoverageStreamAdvanceResult(IntervalContract):
    state: CoverageStreamState
    step: StoredCoverageStreamStep | None
    status: Literal["advanced", "duplicate", "waiting_source", "window_reached"]

    @model_validator(mode="after")
    def honest_result(self) -> "CoverageStreamAdvanceResult":
        if (
            (self.status in ("advanced", "duplicate")) != (self.step is not None)
            or (self.step is not None and self.step.position() != self.state.position)
            or (
                self.status == "window_reached"
                and self.state.position.covered_until != self.state.plan.request.query.end_at
            )
        ):
            raise ValueError("Stream outcome differs from its exact committed step")
        return self
