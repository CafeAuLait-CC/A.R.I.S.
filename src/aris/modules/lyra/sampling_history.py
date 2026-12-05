"""Fold verified GPU frames into bounded cross-page health state."""

import json
from datetime import datetime
from typing import Any

from aris.modules.lyra.gpu_presence_history import advance_gpu_presence, initial_presence_position
from aris.modules.lyra.gpu_presence_schemas import (
    GpuPresenceFrame,
    GpuPresenceIncident,
    GpuPresenceLabel,
)
from aris.modules.lyra.hardware_preview import SamplingIncidentPoint
from aris.modules.lyra.sampling_history_schemas import SamplingIncident, SamplingScanPosition
from aris.modules.lyra.trace_consumer_schemas import trace_fingerprint
from aris.modules.vega.gpu_hardware_schemas import GpuHardwareObservation
from aris.modules.vega.usage_archive_schemas import ArchivedUsageReference, UsageArchiveHeadQuery


def sampling_position(**values: Any) -> SamplingScanPosition:
    draft = SamplingScanPosition.model_construct(**values, fingerprint="0" * 64)
    return SamplingScanPosition.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )


def _incident(**values: Any) -> SamplingIncident:
    draft = SamplingIncident.model_construct(**values, fingerprint="0" * 64)
    return SamplingIncident.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )


def initial_sampling_position(
    source: UsageArchiveHeadQuery, first_seq: int, max_gap_seconds: int
) -> SamplingScanPosition:
    return sampling_position(
        source=source,
        first_seq=first_seq,
        through_seq=first_seq - 1,
        max_gap_seconds=max_gap_seconds,
    )


def _advance_sampling_history(
    position: SamplingScanPosition,
    references: tuple[ArchivedUsageReference, ...],
    hardware: tuple[GpuHardwareObservation, ...],
    *,
    now: datetime,
    track_presence: bool,
) -> tuple[SamplingScanPosition, tuple[SamplingIncident, ...], tuple[GpuPresenceIncident, ...]]:
    if (
        len(references) > 128
        or tuple(item.seq for item in references)
        != tuple(range(position.through_seq + 1, position.through_seq + len(references) + 1))
        or any(
            (item.agent_id, item.node_id) != (position.source.agent_id, position.source.node_id)
            for item in references
        )
        or tuple(value.reference for value in hardware)
        != tuple(item for item in references if item.kind == "telemetry")
        or now.utcoffset() is None
    ):
        raise ValueError("Sampling history requires a consecutive original hardware page")
    if type(track_presence) is not bool or (position.presence is not None and not track_presence):
        raise ValueError("An enabled GPU presence cursor requires its matching scanner")
    presence = position.presence
    if track_presence and presence is None:
        presence = initial_presence_position(
            position.source, position.through_seq + 1, position.max_gap_seconds
        )
    presence_pending = position.presence_pending
    presence_changed: dict[tuple[str, str], GpuPresenceIncident] = {}
    state = {
        name: getattr(position, name)
        for name in SamplingScanPosition.model_fields
        if name
        not in {"fingerprint", "open_incident", "pending_point", "presence", "presence_pending"}
    }
    opened = position.open_incident
    pending = position.pending_point
    changed: dict[str, SamplingIncident] = {}

    def remember(value: SamplingIncident) -> None:
        changed[value.first_error.source_seq] = value

    def finish() -> None:
        nonlocal opened
        if opened is not None:
            remember(
                _incident(
                    **{
                        **{
                            name: getattr(opened, name)
                            for name in SamplingIncident.model_fields
                            if name != "fingerprint"
                        },
                        "outcome": "observation_gap",
                        "recorded_at": now,
                    }
                )
            )
            opened = None
        state["last_independent_at"] = None

    def finalize_pending() -> None:
        nonlocal opened, presence
        if pending is None:
            return
        if presence is not None and presence_pending is not None:
            frame = presence_pending
            if state["quarantined"] or state["conflicted"] or state["pending_quality"] != "ok":
                frame = frame.model_copy(update={"quality": "unavailable", "inventory": None})
            presence, updated = advance_gpu_presence(presence, frame, now=now)
            presence_changed.update(
                ((value.gpu.gpu_uuid, value.first_missing.source_seq), value) for value in updated
            )
        if state["quarantined"] or state["conflicted"] or state["pending_quality"] == "unavailable":
            finish()
            return
        last = state["last_independent_at"]
        if last is not None and pending.sampled_at - last > position.gap:
            finish()
        if state["pending_quality"] == "error":
            if opened is None:
                opened = _incident(
                    source=position.source,
                    first_error=pending,
                    last_error=pending,
                    independent_errors=1,
                    outcome="ongoing",
                    recorded_at=now,
                )
            else:
                opened = _incident(
                    **{
                        **{
                            name: getattr(opened, name)
                            for name in SamplingIncident.model_fields
                            if name != "fingerprint"
                        },
                        "last_error": pending,
                        "independent_errors": opened.independent_errors + 1,
                        "recorded_at": now,
                    }
                )
            remember(opened)
        elif opened is not None:
            remember(
                _incident(
                    **{
                        **{
                            name: getattr(opened, name)
                            for name in SamplingIncident.model_fields
                            if name != "fingerprint"
                        },
                        "outcome": "recovered",
                        "recovery": pending,
                        "recorded_at": now,
                    }
                )
            )
            opened = None
        state["last_independent_at"] = pending.sampled_at

    for value in hardware:
        component, envelope = value.gpu_observed_at, value.reference.observed_at
        high_gpu, high_envelope = state["high_gpu_at"], state["high_envelope_at"]
        signature = trace_fingerprint(
            "gpu_sampling_component",
            json.dumps(
                value.model_dump(mode="json", exclude={"reference", "gpu_observed_at"}),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
        )
        advancing = (high_gpu is None or component > high_gpu) and (
            high_envelope is None or envelope > high_envelope
        )
        if high_gpu is None or component > high_gpu:
            finalize_pending()
        if advancing:
            state["quarantined"] = state["conflicted"] = False
        elif (high_gpu is not None and component < high_gpu) or (
            high_envelope is not None and envelope < high_envelope
        ):
            state["quarantined"] = True
        if high_gpu is not None and component == high_gpu and signature != state["high_signature"]:
            state["conflicted"] = True
        if high_gpu is None or component > high_gpu:
            state["high_gpu_at"], state["high_signature"] = component, signature
            pending = SamplingIncidentPoint(
                source_seq=str(value.reference.seq),
                source_fingerprint=value.reference.fingerprint,
                sampled_at=component,
            )
            state["pending_quality"] = (
                value.gpu_quality
                if value.gpu_quality in {"ok", "error"} and envelope - component <= position.gap
                else "unavailable"
            )
            if presence is not None:
                presence_pending = GpuPresenceFrame(
                    source=position.source,
                    point=pending,
                    quality="ok" if state["pending_quality"] == "ok" else "unavailable",
                    inventory=tuple(
                        GpuPresenceLabel(gpu_uuid=gpu.gpu_uuid, index=gpu.index)
                        for gpu in value.gpus
                    )
                    if state["pending_quality"] == "ok"
                    else None,
                )
        if high_envelope is None or envelope > high_envelope:
            state["high_envelope_at"] = envelope
    state["through_seq"] = references[-1].seq if references else position.through_seq
    return (
        sampling_position(
            **state,
            open_incident=opened,
            pending_point=pending,
            presence=presence,
            presence_pending=presence_pending,
        ),
        tuple(changed[key] for key in sorted(changed, key=int)),
        tuple(
            presence_changed[key]
            for key in sorted(presence_changed, key=lambda value: (int(value[1]), value[0]))
        ),
    )


def advance_sampling_history(
    position: SamplingScanPosition,
    references: tuple[ArchivedUsageReference, ...],
    hardware: tuple[GpuHardwareObservation, ...],
    *,
    now: datetime,
) -> tuple[SamplingScanPosition, tuple[SamplingIncident, ...]]:
    current, incidents, _ = _advance_sampling_history(
        position, references, hardware, now=now, track_presence=False
    )
    return current, incidents


def advance_sampling_with_presence(
    position: SamplingScanPosition,
    references: tuple[ArchivedUsageReference, ...],
    hardware: tuple[GpuHardwareObservation, ...],
    *,
    now: datetime,
) -> tuple[SamplingScanPosition, tuple[SamplingIncident, ...], tuple[GpuPresenceIncident, ...]]:
    return _advance_sampling_history(position, references, hardware, now=now, track_presence=True)
