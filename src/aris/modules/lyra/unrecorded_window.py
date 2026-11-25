"""The configured recording floor can establish absence of coverage, never zero actual use."""

from aris.modules.lyra.window_schemas import SampledUsageWindow


def is_unrecorded_window(window: SampledUsageWindow) -> bool:
    return (
        window.query.owner_id is None
        and window.query.end_at <= window.configuration.recording.recording_start_at
        and window.coverage == "unknown"
        and not window.quota_usage_available
        and window.total_usage_microseconds is None
        and window.recorded_microseconds == window.verified_usage_microseconds == 0
        and window.covered_gpu_microseconds == window.unknown_gpu_microseconds == 0
        and bool(window.cells)
        and all(
            cell.state == "uncovered"
            and cell.reason == "BEFORE_RECORDING_START"
            and cell.owner_id is None
            for cell in window.cells
        )
    )
