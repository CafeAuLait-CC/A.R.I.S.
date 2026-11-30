"""Identity-free GPU time totals from already saved coverage durations."""

from pydantic import Field

from aris.modules.lyra.coverage_rollup import CoverageDuration
from aris.modules.lyra.usage_intervals import IntervalContract


class NodeSamplingCoverage(IntervalContract):
    confirmed_gpu_microseconds: int = Field(ge=0, strict=True)
    unverified_gpu_microseconds: int = Field(ge=0, strict=True)
    uncovered_gpu_microseconds: int = Field(ge=0, strict=True)


def sampling_coverage(durations: tuple[CoverageDuration, ...]) -> NodeSamplingCoverage:
    return NodeSamplingCoverage(
        confirmed_gpu_microseconds=sum(
            row.microseconds for row in durations if row.state in {"recorded", "observed_idle"}
        ),
        unverified_gpu_microseconds=sum(
            row.microseconds for row in durations if row.state == "unknown"
        ),
        uncovered_gpu_microseconds=sum(
            row.microseconds for row in durations if row.state == "uncovered"
        ),
    )
