from sqlalchemy import select, text
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.gpu_presence_repo import GpuPresenceRepository
from aris.modules.lyra.sampling_history_models import SamplingIncidentRow, SamplingScanRow
from aris.modules.lyra.sampling_history_schemas import (
    MAX_SAMPLING_POSITION_CHARACTERS,
    MAX_SAMPLING_RECORD_CHARACTERS,
    SamplingIncident,
    SamplingScanPosition,
)
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class SamplingHistoryRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock(self, source: UsageArchiveHeadQuery) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            key = int(trace_fingerprint("sampling_history_lock", source.model_dump_json())[:15], 16)
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    @staticmethod
    def _failure() -> DomainError:
        return DomainError(
            "DEPENDENCY_UNAVAILABLE", "Saved GPU sampling history is inconsistent", 503
        )

    def position(self, source: UsageArchiveHeadQuery) -> SamplingScanPosition | None:
        row = self.session.get(SamplingScanRow, (source.node_id, source.agent_id))
        if row is None:
            return None
        try:
            raw = row.canonical_position
            if len(raw) > MAX_SAMPLING_POSITION_CHARACTERS:
                raise ValueError("Oversized sampling position")
            value = SamplingScanPosition.model_validate_json(raw)
            if (
                value.source != source
                or value.through_seq != row.through_seq
                or canonical_trace(value) != raw
            ):
                raise ValueError("Sampling cursor metadata differs")
            if value.open_incident is not None:
                opened = self.session.get(
                    SamplingIncidentRow,
                    (
                        source.node_id,
                        source.agent_id,
                        int(value.open_incident.first_error.source_seq),
                    ),
                )
                if opened is None or self._read(opened, source) != value.open_incident:
                    raise ValueError("Open sampling incident differs from its cursor")
            if value.presence is not None:
                opened_presence = {
                    (
                        card.gpu.gpu_uuid,
                        int(card.open_incident.first_missing.source_seq),
                    ): card.open_incident
                    for card in value.presence.cards
                    if card.open_incident is not None
                }
                if (
                    GpuPresenceRepository(self.session).get_many(source, tuple(opened_presence))
                    != opened_presence
                ):
                    raise ValueError("Open GPU presence episodes differ from their original cursor")
            return value
        except (ValueError, TypeError, RecursionError):
            raise self._failure() from None

    def save(
        self,
        previous: SamplingScanPosition | None,
        current: SamplingScanPosition,
        incidents: tuple[SamplingIncident, ...],
    ) -> None:
        source = current.source
        if previous is not None and (
            previous.source != source
            or previous.first_seq != current.first_seq
            or previous.max_gap_seconds != current.max_gap_seconds
            or current.through_seq <= previous.through_seq
        ):
            raise DomainError("CONFLICT", "Sampling source progress cannot change its range", 409)
        for value in incidents:
            if value.source != source or int(value.last_error.source_seq) > current.through_seq:
                raise DomainError("CONFLICT", "Sampling incident source differs", 409)
            key = (source.node_id, source.agent_id, int(value.first_error.source_seq))
            existing = self.session.get(SamplingIncidentRow, key)
            if existing is None:
                self.session.add(
                    SamplingIncidentRow(
                        node_id=key[0],
                        agent_id=key[1],
                        first_seq=key[2],
                        canonical_record=canonical_trace(value),
                    )
                )
            else:
                before = self._read(existing, source)
                if (
                    before.outcome != "ongoing"
                    or before.first_error != value.first_error
                    or int(before.last_error.source_seq) > int(value.last_error.source_seq)
                    or before.independent_errors > value.independent_errors
                ):
                    raise DomainError(
                        "CONFLICT", "A closed sampling incident cannot be changed", 409
                    )
                existing.canonical_record = canonical_trace(value)
        row = self.session.get(SamplingScanRow, (source.node_id, source.agent_id))
        if (row is None) != (previous is None):
            raise DomainError("CONFLICT", "Sampling source position changed", 409)
        if row is None:
            self.session.add(
                SamplingScanRow(
                    node_id=source.node_id,
                    agent_id=source.agent_id,
                    through_seq=current.through_seq,
                    canonical_position=canonical_trace(current),
                )
            )
        else:
            if previous is None or row.canonical_position != canonical_trace(previous):
                raise DomainError("CONFLICT", "Sampling source position changed", 409)
            row.through_seq, row.canonical_position = current.through_seq, canonical_trace(current)

    def latest(
        self, source: UsageArchiveHeadQuery, *, limit: int, before_seq: int | None
    ) -> tuple[SamplingIncident, ...]:
        row = SamplingIncidentRow
        query = select(row).where(row.node_id == source.node_id, row.agent_id == source.agent_id)
        if before_seq is not None:
            query = query.where(row.first_seq < before_seq)
        return tuple(
            self._read(value, source)
            for value in self.session.scalars(query.order_by(row.first_seq.desc()).limit(limit))
        )

    def _read(self, row: SamplingIncidentRow, source: UsageArchiveHeadQuery) -> SamplingIncident:
        try:
            raw = row.canonical_record
            if len(raw) > MAX_SAMPLING_RECORD_CHARACTERS:
                raise ValueError("Oversized sampling incident")
            value = SamplingIncident.model_validate_json(raw)
            if (
                value.source != source
                or int(value.first_error.source_seq) != row.first_seq
                or canonical_trace(value) != raw
            ):
                raise ValueError("Sampling incident metadata differs")
            return value
        except (ValueError, TypeError, RecursionError):
            raise self._failure() from None
