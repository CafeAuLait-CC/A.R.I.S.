"""An explicit closed-journal source, distinct from fixed-head replay manifests."""

from typing import Any, cast
from uuid import UUID, uuid5

from pydantic import (
    AwareDatetime,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from aris.core.access.history_schemas import HistoricalMappingStability
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerCheck
from aris.modules.lyra.coverage_fragment import StoredCoverageFragment
from aris.modules.lyra.coverage_stream_schemas import CoverageStreamState, StreamFragmentReference
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.vega.usage_archive_schemas import ArchivedReportingPage, UsageArchiveHead


class ConsolidatedFragmentReference(StreamFragmentReference):
    identity_revision: int | None = Field(ge=1, strict=True)
    read_at: AwareDatetime

    @classmethod
    def capture(cls, row: StoredCoverageFragment) -> "ConsolidatedFragmentReference":
        return cls(
            **StreamFragmentReference.of(row).model_dump(),
            identity_revision=row.fragment.identity_revision,
            read_at=row.fragment.read_at,
        )


class ConsolidatedDayEvidence(IntervalContract):
    basis: str = Field(
        default="closed_incremental_coverage", pattern="^closed_incremental_coverage$"
    )
    build_plan_id: UUID
    stream: CoverageStreamState
    fragments: tuple[ConsolidatedFragmentReference, ...] = Field(min_length=1, max_length=4096)
    refreshes: tuple[StoredCoverageFragment, ...] = Field(max_length=128)
    source: UsageArchiveHead
    source_tails: tuple[ArchivedReportingPage, ...] = Field(max_length=32)
    ledger_check: CapturedLedgerCheck
    identity_check: HistoricalMappingStability
    ledger_selection_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    cells_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    read_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "consolidated_day_evidence", canonical_trace(self, exclude={"fingerprint"})
        )

    def effective_fragments(self) -> tuple[ConsolidatedFragmentReference, ...]:
        refreshes = {row.request.id: row for row in self.refreshes}
        result = []
        for row in self.fragments:
            selected_id = uuid5(self.build_plan_id, "refresh/" + str(row.id))
            result.append(
                ConsolidatedFragmentReference.capture(refreshes[selected_id])
                if selected_id in refreshes
                else row
            )
        return tuple(result)

    @model_validator(mode="after")
    def closed_source(self) -> "ConsolidatedDayEvidence":
        plan, position = self.stream.plan, self.stream.position
        query, config = plan.request.query, plan.configuration
        original = {
            uuid5(self.build_plan_id, "refresh/" + str(row.id)): row for row in self.fragments
        }
        for refresh in self.refreshes:
            source_fragment = original.get(refresh.request.id)
            if source_fragment is None or (
                refresh.fragment.source.id != source_fragment.source_id
                or (refresh.fragment.query.start_at, refresh.fragment.query.end_at)
                != (source_fragment.start_at, source_fragment.end_at)
                or refresh.fragment.configuration != config
                or refresh.fragment.read_at > self.read_at
            ):
                raise ValueError("Refreshed fragment differs from its exact journal source")
        if len({row.request.id for row in self.refreshes}) != len(self.refreshes):
            raise ValueError("Refreshed fragments must be unique")
        after = position.source.last_seq if position.source is not None else -1
        for tail in self.source_tails:
            if (
                tail.query.after_seq != after
                or tail.query.through_seq != self.source.highest_committed_seq
                or tail.query.agent_id != config.trace.agent_id
                or tail.query.node_id != query.node_id
                or tail.state == "gap"
                or tail.read_at > self.read_at
                or not tail.reports
            ):
                raise ValueError("Consolidated source tail must be a contiguous metadata prefix")
            after = tail.next_after_seq
        end = query.start_at
        for fragment in self.fragments:
            if (
                fragment.start_at != end
                or fragment.ledger.node_id != query.node_id
                or fragment.read_at > self.read_at
            ):
                raise ValueError("Consolidated fragments must partition their closed day")
            end = fragment.end_at
        check = self.ledger_check
        if (
            query.owner_id is not None
            or position.covered_until != query.end_at
            or position.requires_rebuild
            or position.source is None
            or end != query.end_at
            or len({row.id for row in self.fragments}) != len(self.fragments)
            or self.source.highest_committed_seq < position.source.last_seq
            or after != self.source.highest_committed_seq
            or (self.source.query.agent_id, self.source.query.node_id)
            != (config.trace.agent_id, query.node_id)
            or self.read_at < max(self.source.read_at, position.updated_at)
            or self.source.read_at < query.end_at
            or (check.node_id, check.start_at, check.end_at, check.configuration_fingerprint)
            != (query.node_id, query.start_at, query.end_at, config.fingerprint)
            or not check.sources_unchanged
            or check.anchor != check.checked_through
            or check.captures != len(self.fragments) * len(config.gpu_uuids)
            or not self.identity_check.unchanged
            or self.identity_check.query.node_id != query.node_id
            or tuple(
                (row.end_at, row.through_revision) for row in self.identity_check.query.captures
            )
            != tuple(
                (row.end_at, row.identity_revision)
                for row in self.effective_fragments()
                if row.identity_revision is not None
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Consolidated day evidence differs from its closed captures")
        return self


class OptionalConsolidatedDay(IntervalContract):
    consolidation: ConsolidatedDayEvidence | None = None

    @model_serializer(mode="wrap")
    def preserve_replayed_format(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = cast(dict[str, Any], handler(self))
        if self.consolidation is None:
            data.pop("consolidation", None)
        return data


class ConsolidatedDayReference(IntervalContract):
    build_plan_id: UUID
    stream_id: UUID
    stream_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    position_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    fragments: int = Field(ge=1, le=4096, strict=True)
    evidence_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @classmethod
    def of(cls, value: ConsolidatedDayEvidence) -> "ConsolidatedDayReference":
        return cls(
            build_plan_id=value.build_plan_id,
            stream_id=value.stream.plan.request.id,
            stream_fingerprint=value.stream.plan.fingerprint,
            position_fingerprint=value.stream.position.fingerprint,
            fragments=len(value.fragments),
            evidence_fingerprint=value.fingerprint,
        )
