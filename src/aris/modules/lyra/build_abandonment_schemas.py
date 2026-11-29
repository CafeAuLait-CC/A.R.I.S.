"""Explicit retirement of one unfinished build, never a substitute usage result."""

from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.coverage_build_schemas import completed_coverage_window_id
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_schemas import UsageWindowQuery
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class AbandonCoverageBuild(IntervalContract):
    plan_id: UUID
    source: UsageArchiveHeadQuery
    query: UsageWindowQuery
    configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class BuildAbandonmentContext(IntervalContract):
    actor_id: UUID
    command_id: UUID
    request_id: str = Field(min_length=1, max_length=128)


class AbandonedCoverageBuild(IntervalContract):
    request: AbandonCoverageBuild
    context: BuildAbandonmentContext
    abandoned_at: AwareDatetime
    plan_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    last_revision: int | None = Field(default=None, ge=1)
    last_step_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def window_id(self) -> UUID:
        return completed_coverage_window_id(self.request.plan_id)

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "abandoned_coverage_build", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def bound_receipt(self) -> "AbandonedCoverageBuild":
        if (
            self.request.query.node_id != self.request.source.node_id
            or self.abandoned_at < self.request.query.end_at
            or (self.last_revision is None) != (self.last_step_fingerprint is None)
            or (self.last_revision is not None and self.plan_fingerprint is None)
            or self.fingerprint != self.content_fingerprint()
            or len(canonical_trace(self).encode()) > 8192
        ):
            raise ValueError("Abandoned build differs from its exact closed target")
        return self
