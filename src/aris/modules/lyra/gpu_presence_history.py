"""Fold finalized independent inventories into exception-only GPU presence intervals."""

from datetime import datetime, timedelta
from typing import Any

from aris.modules.lyra.gpu_presence_schemas import (
    GpuPresenceFrame,
    GpuPresenceIncident,
    GpuPresencePosition,
    TrackedGpuPresence,
)
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


def presence_position(**values: Any) -> GpuPresencePosition:
    if "cards" in values:
        values["cards"] = tuple(sorted(values["cards"], key=lambda card: card.gpu.gpu_uuid))
    draft = GpuPresencePosition.model_construct(**values, fingerprint="0" * 64)
    return GpuPresencePosition.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )


def presence_incident(**values: Any) -> GpuPresenceIncident:
    draft = GpuPresenceIncident.model_construct(**values, fingerprint="0" * 64)
    return GpuPresenceIncident.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )


def initial_presence_position(
    source: UsageArchiveHeadQuery, first_seq: int, max_gap_seconds: int = 180
) -> GpuPresencePosition:
    return presence_position(source=source, first_seq=first_seq, max_gap_seconds=max_gap_seconds)


def advance_gpu_presence(
    previous: GpuPresencePosition, frame: GpuPresenceFrame, *, now: datetime
) -> tuple[GpuPresencePosition, tuple[GpuPresenceIncident, ...]]:
    """Only already finalized frames belong here, never raw same-time cached copies.

    The scanner must quarantine conflicting, stale and clock-regressed component
    times before invoking this fold. A missing card is only an observation about
    this source's reported inventory; no failure cause or user usage is inferred.
    """
    previous = GpuPresencePosition.model_validate(previous.model_dump(mode="json"))
    frame = GpuPresenceFrame.model_validate(frame.model_dump(mode="json"))
    point, last = frame.point, previous.last_point
    if (
        frame.source != previous.source
        or int(point.source_seq) < previous.first_seq
        or now.utcoffset() is None
    ):
        raise ValueError(
            "Presence fold requires the same verified source and an aware current time"
        )
    if last is not None and point == last and frame.fingerprint == previous.last_frame_fingerprint:
        return previous, ()
    if last is not None and (
        int(point.source_seq) <= int(last.source_seq) or point.sampled_at <= last.sampled_at
    ):
        raise ValueError(
            "Presence frames must be independent, ordered and free of clock regression"
        )
    cards = {card.gpu.gpu_uuid: card for card in previous.cards}
    changed: dict[str, GpuPresenceIncident] = {}

    def remember(value: GpuPresenceIncident) -> None:
        changed[value.gpu.gpu_uuid] = value

    def close_uncertain() -> None:
        for card in cards.values():
            opened = card.open_incident
            if opened is not None:
                remember(
                    presence_incident(
                        **{
                            **{
                                name: getattr(opened, name)
                                for name in type(opened).model_fields
                                if name != "fingerprint"
                            },
                            "outcome": "observation_gap",
                            "observation_lost": point,
                            "recorded_at": now,
                        }
                    )
                )
        cards.clear()

    if frame.quality == "unavailable" or (
        last is not None
        and point.sampled_at - last.sampled_at > timedelta(seconds=previous.max_gap_seconds)
    ):
        close_uncertain()
    if frame.quality == "ok":
        assert frame.inventory is not None
        found = {gpu.gpu_uuid: gpu for gpu in frame.inventory}
        for uuid, card in tuple(cards.items()):
            if uuid in found:
                if card.open_incident is not None:
                    remember(
                        presence_incident(
                            **{
                                **{
                                    name: getattr(card.open_incident, name)
                                    for name in type(card.open_incident).model_fields
                                    if name != "fingerprint"
                                },
                                "outcome": "recovered",
                                "recovery": point,
                                "recorded_at": now,
                            }
                        )
                    )
                cards[uuid] = TrackedGpuPresence(gpu=found[uuid], last_present=point)
                continue
            opened = card.open_incident
            if opened is None:
                opened = presence_incident(
                    source=previous.source,
                    gpu=card.gpu,
                    previous_present=card.last_present,
                    first_missing=point,
                    last_missing=point,
                    independent_missing=1,
                    outcome="ongoing",
                    recorded_at=now,
                )
            else:
                opened = presence_incident(
                    **{
                        **{
                            name: getattr(opened, name)
                            for name in type(opened).model_fields
                            if name != "fingerprint"
                        },
                        "last_missing": point,
                        "independent_missing": opened.independent_missing + 1,
                        "recorded_at": now,
                    }
                )
            cards[uuid] = TrackedGpuPresence(
                gpu=card.gpu, last_present=card.last_present, open_incident=opened
            )
            remember(opened)
        for uuid in found.keys() - cards.keys():
            cards[uuid] = TrackedGpuPresence(gpu=found[uuid], last_present=point)
    values: dict[str, Any] = {
        name: getattr(previous, name)
        for name in type(previous).model_fields
        if name not in {"fingerprint", "last_point", "last_frame_fingerprint", "cards"}
    }
    current = presence_position(
        **values,
        last_point=point,
        last_frame_fingerprint=frame.fingerprint,
        cards=tuple(cards.values()),
    )
    return current, tuple(changed[uuid] for uuid in sorted(changed))
