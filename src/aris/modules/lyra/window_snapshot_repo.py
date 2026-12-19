"""Lyra snapshot queries; all cross-domain evidence comes through public services."""

from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, LargeBinary, and_, case, cast, exists, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.day_detail_models import DayDetailRetirementRow
from aris.modules.lyra.day_detail_repo import DayDetailRepository
from aris.modules.lyra.day_provenance import DaySnapshotProvenance
from aris.modules.lyra.models import UsageCoverageManifestRow, UsageWindowSnapshotRow
from aris.modules.lyra.quota_evidence_schemas import (
    QuotaEvidenceListQuery,
    QuotaEvidenceSelection,
    QuotaEvidenceWindow,
)
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.window_provenance import WindowSnapshotProvenance
from aris.modules.lyra.window_reader_schemas import SavedWindowSummary, WindowListQuery
from aris.modules.lyra.window_retirement_models import WindowDetailRetirementRow
from aris.modules.lyra.window_retirement_repo import WindowDetailRetirementRepository
from aris.modules.lyra.window_schemas import MAX_WINDOW_SOURCE_BYTES
from aris.modules.lyra.window_snapshot_schemas import (
    MAX_WINDOW_SNAPSHOT_BYTES,
    StoredUsageWindow,
    WindowManifestSelection,
)


class UsageWindowRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def available_detail() -> ColumnElement[bool]:
        return ~exists(
            select(DayDetailRetirementRow.id).where(
                DayDetailRetirementRow.snapshot_id == UsageWindowSnapshotRow.id
            )
        ) & ~exists(
            select(WindowDetailRetirementRow.id).where(
                WindowDetailRetirementRow.snapshot_id == UsageWindowSnapshotRow.id
            )
        )

    def stored_body_bytes(self, node_id: str, ids: tuple[UUID, ...]) -> dict[UUID, int]:
        row = UsageWindowSnapshotRow
        size = (
            func.pg_column_size(row.canonical_snapshot)
            if self.session.get_bind().dialect.name == "postgresql"
            else func.length(cast(row.canonical_snapshot, LargeBinary))
        )
        return {
            UUID(id): int(count)
            for id, count in self.session.execute(
                select(row.id, size).where(
                    row.node_id == node_id,
                    row.owner_id.is_(None),
                    self.available_detail(),
                    row.id.in_(tuple(str(id) for id in ids)),
                )
            )
        }

    def node_fingerprints(self, node_id: str, ids: tuple[UUID, ...]) -> dict[UUID, str]:
        row = UsageWindowSnapshotRow
        selected = self.session.execute(
            select(row.id, row.fingerprint).where(
                row.node_id == node_id,
                row.owner_id.is_(None),
                row.id.in_(tuple(str(id) for id in ids)),
            )
        )
        return {UUID(id): fingerprint for id, fingerprint in selected}

    def interval_fingerprints(self, node_id: str, ids: tuple[UUID, ...]) -> dict[UUID, str]:
        row = UsageWindowSnapshotRow
        selected = self.session.execute(
            select(row.id, row.fingerprint).where(
                row.node_id == node_id,
                row.owner_id.is_(None),
                row.id.in_(tuple(str(id) for id in ids)),
                self.available_detail(),
            )
        )
        return {UUID(id): fingerprint for id, fingerprint in selected}

    def retention_bindings(
        self, node_id: str, ids: tuple[UUID, ...]
    ) -> dict[UUID, tuple[str, bool]]:
        row = UsageWindowSnapshotRow
        rows = self.session.execute(
            select(row.id, row.fingerprint, self.available_detail()).where(
                row.id.in_(tuple(map(str, ids))), row.node_id == node_id, row.owner_id.is_(None)
            )
        )
        return {UUID(id): (fingerprint, live) for id, fingerprint, live in rows}

    def build_references(
        self, node_id: str, id: UUID, expected_fingerprint: str
    ) -> tuple[UUID | None, UUID | None]:
        """Read fixed build hints without fetching a window's interval body."""
        row = UsageWindowSnapshotRow
        if self.session.get_bind().dialect.name == "postgresql":
            body = cast(row.canonical_snapshot, JSONB)
            build_id = func.jsonb_extract_path_text(body, "consolidation", "build_plan_id")
            manifest_id = func.jsonb_extract_path_text(body, "request", "manifests", "0", "id")
        else:
            build_id = func.json_extract(row.canonical_snapshot, "$.consolidation.build_plan_id")
            manifest_id = func.json_extract(row.canonical_snapshot, "$.request.manifests[0].id")
        found = self.session.execute(
            select(row.fingerprint, self.available_detail(), build_id, manifest_id).where(
                row.id == str(id), row.node_id == node_id, row.owner_id.is_(None)
            )
        ).one_or_none()
        if found is None or found[0] != expected_fingerprint or not found[1]:
            raise DomainError("CONFLICT", "Preserved window binding is unavailable", 409)
        try:
            return (
                UUID(found[2]) if found[2] is not None else None,
                UUID(found[3]) if found[3] is not None else None,
            )
        except (ValueError, TypeError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Preserved build binding differs", 503
            ) from None

    def quota_selections(self, query: QuotaEvidenceListQuery) -> tuple[QuotaEvidenceWindow, ...]:
        """Own-target metadata, including node snapshots projectable to that owner."""
        row = UsageWindowSnapshotRow
        clauses = [
            row.node_id == query.node_id,
            self.available_detail(),
            or_(row.owner_id.is_(None), row.owner_id == str(query.owner_id)),
            row.start_at < query.end_at,
            row.end_at > query.start_at,
        ]
        if query.before is not None:
            clauses.append(
                or_(
                    row.created_at < query.before.created_at,
                    and_(row.created_at == query.before.created_at, row.id < str(query.before.id)),
                )
            )
        values = self.session.execute(
            select(row.id, row.fingerprint, row.start_at, row.end_at, row.created_at)
            .where(*clauses)
            .order_by(row.created_at.desc(), row.id.desc())
            .limit(query.limit + 1)
        )
        try:
            return tuple(
                QuotaEvidenceWindow(
                    selection=QuotaEvidenceSelection(
                        snapshot_id=value.id,
                        expected_snapshot_fingerprint=value.fingerprint,
                        node_id=query.node_id,
                        owner_id=query.owner_id,
                    ),
                    start_at=utc(value.start_at),
                    end_at=utc(value.end_at),
                    created_at=utc(value.created_at),
                )
                for value in values
            )
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Historical window directory is inconsistent", 503
            ) from None

    def summaries(
        self, query: WindowListQuery, *, include_node_for_owner: bool = False
    ) -> tuple[SavedWindowSummary, ...]:
        row = UsageWindowSnapshotRow
        if include_node_for_owner and query.owner_id is None:
            raise ValueError("shared snapshots require one explicit personal owner")

        def field(name: str) -> ColumnElement[Any]:
            if self.session.get_bind().dialect.name == "postgresql":
                return func.jsonb_extract_path_text(
                    cast(row.canonical_snapshot, JSONB), "window", name
                )
            return func.json_extract(row.canonical_snapshot, "$.window." + name)

        clauses = [
            row.node_id == query.node_id,
            self.available_detail(),
            row.end_at > query.start_at,
            row.start_at < query.end_at,
            or_(row.owner_id == str(query.owner_id), row.owner_id.is_(None))
            if include_node_for_owner
            else row.owner_id == str(query.owner_id)
            if query.owner_id is not None
            else row.owner_id.is_(None),
        ]
        if query.before is not None:
            clauses.append(
                or_(
                    row.created_at < query.before.created_at,
                    and_(row.created_at == query.before.created_at, row.id < str(query.before.id)),
                )
            )
        rows = self.session.execute(
            select(
                row.id,
                row.node_id,
                row.owner_id,
                row.start_at,
                row.end_at,
                row.created_at,
                field("coverage").label("coverage"),
                *(
                    (
                        case((row.owner_id.is_(None), None), else_=cast(field(name), BigInteger))
                        if include_node_for_owner
                        else cast(field(name), BigInteger)
                    ).label(name)
                    for name in (
                        "recorded_microseconds",
                        "verified_usage_microseconds",
                        "total_usage_microseconds",
                    )
                ),
            )
            .where(*clauses)
            .order_by(row.created_at.desc(), row.id.desc())
            .limit(query.limit + 1)
        ).mappings()
        try:
            return tuple(
                SavedWindowSummary.model_validate(
                    {
                        **dict(value),
                        **(
                            {
                                "owner_id": query.owner_id,
                                "recorded_microseconds": None,
                                "verified_usage_microseconds": None,
                                "total_usage_microseconds": None,
                                "summary_totals": "not_loaded",
                            }
                            if include_node_for_owner and value["owner_id"] is None
                            else {}
                        ),
                        **{key: utc(value[key]) for key in ("start_at", "end_at", "created_at")},
                    }
                )
                for value in rows
            )
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored window summaries are inconsistent", 503
            ) from None

    def scope(self, id: UUID) -> tuple[str, UUID | None] | None:
        row = self.session.execute(
            select(UsageWindowSnapshotRow.node_id, UsageWindowSnapshotRow.owner_id).where(
                UsageWindowSnapshotRow.id == str(id)
            )
        ).one_or_none()
        return (row[0], UUID(row[1]) if row[1] is not None else None) if row is not None else None

    def check_manifest_bytes(self, selections: tuple[WindowManifestSelection, ...]) -> None:
        if not selections:
            return
        column = UsageCoverageManifestRow.canonical_manifest
        length = (
            func.octet_length(column)
            if self.session.get_bind().dialect.name == "postgresql"
            else func.length(cast(column, LargeBinary))
        )
        count, size = self.session.execute(
            select(func.count(), func.coalesce(func.sum(length), 0)).where(
                UsageCoverageManifestRow.id.in_([str(item.id) for item in selections])
            )
        ).one()
        if count != len(selections):
            raise DomainError("NOT_FOUND", "Selected window manifest not found", 404)
        if size > MAX_WINDOW_SOURCE_BYTES:
            raise DomainError(
                "USAGE_REPORT_TOO_LARGE", "Window source manifests exceed the byte budget", 503
            )

    def get(self, id: UUID) -> StoredUsageWindow | None:
        return self._detail(self.retained(id))

    @staticmethod
    def _detail(
        value: StoredUsageWindow | DaySnapshotProvenance | WindowSnapshotProvenance | None,
    ) -> StoredUsageWindow | None:
        if isinstance(value, WindowSnapshotProvenance):
            raise DomainError(
                "USAGE_DETAIL_EXPIRED",
                "Historical interval detail is past its retention period",
                410,
            )
        if isinstance(value, DaySnapshotProvenance):
            raise DomainError(
                "USAGE_DETAIL_EXPIRED", "Daily interval detail is past its retention period", 410
            )
        return value

    def retained(
        self, id: UUID
    ) -> StoredUsageWindow | DaySnapshotProvenance | WindowSnapshotProvenance | None:
        row = (
            self.session.execute(
                select(*UsageWindowSnapshotRow.__table__.c).where(
                    UsageWindowSnapshotRow.id == str(id)
                )
            )
            .mappings()
            .one_or_none()
        )
        return None if row is None else self._decode(id, row)

    def current_days(self, ids: tuple[UUID, ...]) -> dict[UUID, StoredUsageWindow]:
        """Fetch the budgeted completed days of one current week in one round trip."""
        if not ids:
            return {}
        if len(ids) > 6 or len(set(ids)) != len(ids):
            raise ValueError("Current week requires at most six distinct completed days")
        requested = {str(id): id for id in ids}
        rows = self.session.execute(
            select(*UsageWindowSnapshotRow.__table__.c).where(
                UsageWindowSnapshotRow.id.in_(tuple(requested))
            )
        ).mappings()
        result = {}
        for row in rows:
            id = requested[row["id"]]
            detail = self._detail(self._decode(id, row))
            if detail is not None:
                result[id] = detail
        return result

    def _decode(
        self, id: UUID, row: RowMapping
    ) -> StoredUsageWindow | DaySnapshotProvenance | WindowSnapshotProvenance:
        try:
            raw = row["canonical_snapshot"]
            if len(raw.encode()) > MAX_WINDOW_SNAPSHOT_BYTES:
                raise ValueError("oversized window snapshot")
            if raw.startswith('{"assessment_scope":"retired_legacy_window_detail",'):
                receipt = WindowDetailRetirementRepository(self.session).get(id)
                if receipt is None:
                    raise ValueError("Expired historical window has no exact receipt")
                return receipt.provenance
            if raw.startswith('{"assessment_scope":"retired_day_detail",'):
                evidence = DayDetailRepository(self.session).completed_with_provenance(id)
                if evidence is None:
                    raise ValueError("Retired detail has no exact completion receipt")
                return evidence[1]
            result = StoredUsageWindow.model_validate_json(raw)
            query = result.request.query
            if canonical_trace(result) != raw or (
                str(result.request.id),
                str(result.event_id),
                query.node_id,
                str(query.owner_id) if query.owner_id is not None else None,
                query.start_at,
                query.end_at,
                result.created_at,
                result.fingerprint,
            ) != (
                row["id"],
                row["event_id"],
                row["node_id"],
                row["owner_id"],
                utc(row["start_at"]),
                utc(row["end_at"]),
                utc(row["created_at"]),
                row["fingerprint"],
            ):
                raise ValueError("window snapshot metadata differs")
            return result
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stored window snapshot is inconsistent", 503
            ) from None

    def append(self, value: StoredUsageWindow) -> None:
        query = value.request.query
        self.session.add(
            UsageWindowSnapshotRow(
                id=str(value.request.id),
                event_id=str(value.event_id),
                node_id=query.node_id,
                owner_id=str(query.owner_id) if query.owner_id is not None else None,
                start_at=query.start_at,
                end_at=query.end_at,
                created_at=value.created_at,
                fingerprint=value.fingerprint,
                canonical_snapshot=canonical_trace(value),
            )
        )
