"""Recover only the exact original entry; one index point does not verify the whole segment."""

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Integer, LargeBinary, String, Text, cast, func, literal, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.derivation_retirement_models import DerivationRetirementRow
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.entry_retirement_models import (
    LedgerEntryRetirementRow,
    LedgerPostingConfigurationRow,
)
from aris.modules.lyra.entry_retirement_schemas import LedgerEntryRetirement, entry_tombstone
from aris.modules.lyra.ledger_entry_decode import decode_ledger_entry
from aris.modules.lyra.ledger_entry_provenance import original_entry_from_index
from aris.modules.lyra.ledger_schemas import (
    UsageLedgerEntry,
    UsagePostingConfiguration,
    canonical_ledger,
)
from aris.modules.lyra.ledger_segment_schemas import LedgerEntryIndex
from aris.modules.lyra.models import LedgerSegmentRow, UsageLedgerEntryRow


@dataclass(frozen=True)
class RetiredLedgerEntry:
    retirement: LedgerEntryRetirement
    original: UsageLedgerEntry


class LedgerEntryRetirementRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def _point(self) -> Any:
        segment, entry = LedgerSegmentRow, UsageLedgerEntryRow
        offset = cast(entry.revision - segment.first_revision, Integer)
        if self.db.get_bind().dialect.name == "postgresql":
            return (
                cast(segment.canonical_segment, JSONB)
                .op("->", return_type=JSONB)(literal("entries"))
                .op("->", return_type=JSONB)(offset)
            )
        return func.json_extract(
            segment.canonical_segment,
            literal("$.entries[") + cast(offset, String) + literal("]"),
        )

    def get_many(self, ids: tuple[UUID, ...]) -> dict[UUID, RetiredLedgerEntry]:
        if len(ids) > 128 or len(set(ids)) != len(ids):
            raise ValueError("Retired entry reads require at most 128 unique IDs")
        if not ids:
            return {}
        r, e, s, c, source = (
            LedgerEntryRetirementRow,
            UsageLedgerEntryRow,
            LedgerSegmentRow,
            LedgerPostingConfigurationRow,
            DerivationRetirementRow,
        )

        def scope(statement: Any) -> Any:
            return (
                statement.select_from(r)
                .join(e, e.id == r.entry_id)
                .join(s, s.id == r.segment_id)
                .join(c, c.fingerprint == r.posting_configuration_fingerprint)
                .join(source, source.derivation_id == r.derivation_id)
                .where(r.entry_id.in_(tuple(str(id) for id in ids)))
            )

        def size(column: Any) -> Any:
            return (
                func.octet_length(column)
                if self.db.get_bind().dialect.name == "postgresql"
                else func.length(cast(column, LargeBinary))
            )

        point = self._point()
        lengths = self.db.execute(
            scope(
                select(
                    r.entry_id,
                    size(cast(point, Text)),
                    size(c.canonical_configuration),
                    size(source.canonical_receipt),
                )
            )
        ).all()
        if (
            any(any(type(n) is not int or n < 1 for n in row[1:]) for row in lengths)
            or sum(sum(row[1:]) for row in lengths) > 2 * 1024 * 1024
        ):
            raise DomainError("USAGE_SOURCE_TOO_LARGE", "Split retired entry dependencies", 503)
        rows = self.db.execute(
            scope(
                select(
                    r,
                    *e.__table__.c,
                    c.canonical_configuration.label("_configuration"),
                    s.node_id.label("_segment_node"),
                    s.fingerprint.label("_segment_fingerprint"),
                    s.first_revision.label("_segment_first"),
                    s.last_revision.label("_segment_last"),
                    point.label("_point"),
                )
            )
        ).all()
        caps = DerivationRetirementRepository(self.db).get_many(
            tuple(UUID(row[0].derivation_id) for row in rows)
        )
        result = {}
        try:
            if len(rows) != len(lengths):
                raise ValueError("Retired entry sources changed")
            for row in rows:
                saved, metadata = row[0], row._mapping
                attributes: dict[str, Any] = {
                    name: getattr(saved, name)
                    for name in LedgerEntryRetirement.model_fields
                    if name != "assessment_scope"
                }
                attributes["retired_at"] = utc(saved.retired_at)
                value = LedgerEntryRetirement(**attributes)
                cap = caps.get(value.derivation_id)
                raw_point = metadata["_point"]
                indexed = LedgerEntryIndex.model_validate(
                    json.loads(raw_point) if isinstance(raw_point, str) else raw_point
                )
                config = UsagePostingConfiguration.model_validate_json(metadata["_configuration"])
                if (
                    cap is None
                    or value.work_id != cap.work_id
                    or value.derivation_retirement_fingerprint != cap.fingerprint
                    or value.retired_at < cap.retired_at
                    or metadata["_segment_node"] != cap.provenance.node_id
                    or metadata["_segment_fingerprint"] != value.segment_fingerprint
                    or not metadata["_segment_first"]
                    <= indexed.revision
                    <= metadata["_segment_last"]
                    or indexed.entry_id != value.entry_id
                    or indexed.revision != metadata["revision"]
                    or config.fingerprint != value.posting_configuration_fingerprint
                    or canonical_ledger(config) != metadata["_configuration"]
                    or entry_tombstone(value) != saved.canonical_tombstone
                    or saved.canonical_tombstone != metadata["canonical_entry"]
                ):
                    raise ValueError("Retired entry differs from its original bound source")
                original = original_entry_from_index(
                    indexed,
                    cap,
                    config,
                    event_id=UUID(metadata["event_id"]),
                    request_id=value.original_request_id,
                )
                raw = canonical_ledger(original)
                if len(raw.encode()) != value.original_body_bytes:
                    raise ValueError("Retired entry differs from its original size")
                original = decode_ledger_entry({**metadata, "canonical_entry": raw})
                result[value.entry_id] = RetiredLedgerEntry(value, original)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Retired ledger entry is inconsistent", 503
            ) from None
        return result

    def append_many(
        self, values: tuple[tuple[LedgerEntryRetirement, UsagePostingConfiguration], ...]
    ) -> int:
        if not 1 <= len(values) <= 16 or len({value.entry_id for value, _ in values}) != len(
            values
        ):
            raise ValueError("Entry retirement writes require one to sixteen unique measurements")
        newly_saved_bytes = 0
        for value, config in values:
            config = UsagePostingConfiguration.model_validate(config.model_dump(mode="json"))
            raw = canonical_ledger(config)
            if config.fingerprint != value.posting_configuration_fingerprint:
                raise ValueError("Retired entry differs from its exact shared configuration")
            insert = pg_insert if self.db.get_bind().dialect.name == "postgresql" else sqlite_insert
            inserted = self.db.execute(
                insert(LedgerPostingConfigurationRow)
                .values(fingerprint=config.fingerprint, canonical_configuration=raw)
                .on_conflict_do_nothing(index_elements=["fingerprint"])
                .returning(LedgerPostingConfigurationRow.fingerprint)
            ).scalar_one_or_none()
            if inserted:
                newly_saved_bytes += len(raw.encode())
            saved = self.db.get(LedgerPostingConfigurationRow, config.fingerprint)
            if saved is None or saved.canonical_configuration != raw:
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Shared recording context differs", 503)
            self.db.add(
                LedgerEntryRetirementRow(
                    **{
                        name: str(field) if isinstance(field, UUID) else field
                        for name, field in value.model_dump().items()
                        if name != "assessment_scope"
                    },
                    canonical_tombstone=entry_tombstone(value),
                )
            )
        self.db.flush()
        saved_entries = self.get_many(tuple(value.entry_id for value, _ in values))
        if {id: item.retirement for id, item in saved_entries.items()} != {
            value.entry_id: value for value, _ in values
        }:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Retired entries were not saved", 503)
        return newly_saved_bytes
