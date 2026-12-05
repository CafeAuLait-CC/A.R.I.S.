"""Presence episodes remain separate from collection failure, usage and machine availability."""

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.gpu_presence_models import GpuPresenceIncidentRow
from aris.modules.lyra.gpu_presence_schemas import GpuPresenceIncident, GpuPresencePosition
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class GpuPresenceRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _read(row: GpuPresenceIncidentRow, source: UsageArchiveHeadQuery) -> GpuPresenceIncident:
        try:
            if len(row.canonical_record) > 8192:
                raise ValueError("Oversized GPU presence incident")
            value = GpuPresenceIncident.model_validate_json(row.canonical_record)
            if (
                value.source != source
                or (
                    source.node_id,
                    source.agent_id,
                    int(value.first_missing.source_seq),
                    value.gpu.gpu_uuid,
                )
                != (row.node_id, row.agent_id, row.first_seq, row.gpu_uuid)
                or canonical_trace(value) != row.canonical_record
            ):
                raise ValueError("GPU presence incident differs from its indexed source")
            return value
        except (ValueError, TypeError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Saved GPU presence history is inconsistent", 503
            ) from None

    def get_many(
        self, source: UsageArchiveHeadQuery, keys: tuple[tuple[str, int], ...]
    ) -> dict[tuple[str, int], GpuPresenceIncident]:
        if len(keys) > 128 or len(set(keys)) != len(keys):
            raise ValueError("Open GPU presence reads require at most 128 distinct keys")
        if not keys:
            return {}
        return {
            (record.gpu_uuid, record.first_seq): self._read(record, source)
            for record in self._rows(source, keys)
        }

    def _rows(
        self, source: UsageArchiveHeadQuery, keys: tuple[tuple[str, int], ...]
    ) -> tuple[GpuPresenceIncidentRow, ...]:
        row = GpuPresenceIncidentRow
        records = self.db.scalars(
            select(row).where(
                row.node_id == source.node_id,
                row.agent_id == source.agent_id,
                or_(*(and_(row.gpu_uuid == uuid, row.first_seq == seq) for uuid, seq in keys)),
            )
        )
        return tuple(records)

    def save(
        self, current: GpuPresencePosition, incidents: tuple[GpuPresenceIncident, ...]
    ) -> None:
        if len(incidents) > 8192 or len(
            {(item.gpu.gpu_uuid, item.first_missing.source_seq) for item in incidents}
        ) != len(incidents):
            raise ValueError("Presence batch contains duplicate or excessive episodes")
        source = current.source
        if sum(len(canonical_trace(value).encode()) for value in incidents) > 1048576:
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split GPU presence episode writes", 503)
        keys = tuple(
            (value.gpu.gpu_uuid, int(value.first_missing.source_seq)) for value in incidents
        )
        existing_rows: dict[tuple[str, int], GpuPresenceIncidentRow] = {}
        for offset in range(0, len(keys), 128):
            existing_rows.update(
                ((row.gpu_uuid, row.first_seq), row)
                for row in self._rows(source, keys[offset : offset + 128])
            )
        for incident in incidents:
            value = GpuPresenceIncident.model_validate(incident.model_dump(mode="json"))
            closing = value.recovery or value.observation_lost or value.last_missing
            if (
                value.source != source
                or current.last_point is None
                or not current.first_seq
                <= int(value.first_missing.source_seq)
                <= int(closing.source_seq)
                <= int(current.last_point.source_seq)
            ):
                raise DomainError(
                    "CONFLICT", "Presence episode differs from its confirmed source progress", 409
                )
            key = (
                source.node_id,
                source.agent_id,
                int(value.first_missing.source_seq),
                value.gpu.gpu_uuid,
            )
            existing = existing_rows.get((value.gpu.gpu_uuid, int(value.first_missing.source_seq)))
            raw = canonical_trace(value)
            if len(raw) > 8192:
                raise DomainError(
                    "USAGE_SOURCE_TOO_LARGE", "GPU presence episode exceeds its budget", 503
                )
            if existing is None:
                self.db.add(
                    GpuPresenceIncidentRow(
                        node_id=key[0],
                        agent_id=key[1],
                        first_seq=key[2],
                        gpu_uuid=key[3],
                        canonical_record=raw,
                    )
                )
            else:
                before = self._read(existing, source)
                if before == value:
                    continue
                if (
                    before.outcome != "ongoing"
                    or before.first_missing != value.first_missing
                    or before.previous_present != value.previous_present
                    or before.gpu != value.gpu
                    or int(before.last_missing.source_seq) > int(value.last_missing.source_seq)
                    or before.last_missing.sampled_at > value.last_missing.sampled_at
                    or before.independent_missing > value.independent_missing
                ):
                    raise DomainError(
                        "CONFLICT", "Closed GPU presence history cannot be changed", 409
                    )
                existing.canonical_record = raw

    def latest(
        self, source: UsageArchiveHeadQuery, *, limit: int, before: tuple[int, str] | None
    ) -> tuple[GpuPresenceIncident, ...]:
        row = GpuPresenceIncidentRow
        statement = select(row).where(
            row.node_id == source.node_id, row.agent_id == source.agent_id
        )
        if before is not None:
            seq, uuid = before
            statement = statement.where(
                (row.first_seq < seq) | ((row.first_seq == seq) & (row.gpu_uuid > uuid))
            )
        return tuple(
            self._read(record, source)
            for record in self.db.scalars(
                statement.order_by(row.first_seq.desc(), row.gpu_uuid.asc()).limit(limit)
            )
        )
