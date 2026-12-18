from dataclasses import dataclass
from typing import Any

from sqlalchemy import BigInteger, DateTime, and_, literal, select, tuple_, union_all
from sqlalchemy.orm import Session

from aris.core.access.history_read_scope import (
    MAX_SNAPSHOT_MAPPING_KEYS,
    MAX_SNAPSHOT_MAPPING_ROWS,
    MAX_SNAPSHOT_USER_HISTORY,
    mapping_snapshot_reads,
)
from aris.core.access.history_schemas import (
    MAX_HISTORICAL_MAPPING_QUERIES,
    MAX_MAPPING_HISTORY_CHANGES,
    HistoricalMappingStabilityQuery,
    HistoricalMappingValue,
    HistoricalNodeUserQuery,
    MappingHistoryEntry,
    mapping_history_fingerprint,
)
from aris.core.access.models import AccessDirectoryState, NodeUserMapping, NodeUserMappingHistory
from aris.core.contracts import DomainError
from aris.core.time import utc


@dataclass(frozen=True, slots=True)
class MappingProjection:
    latest: MappingHistoryEntry | None
    current: HistoricalMappingValue | None
    latest_by_time: bool = False


class MappingHistoryRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def revision(self) -> int | None:
        scope = mapping_snapshot_reads(self.session)
        if scope is not None and scope.revision_read:
            return scope.revision
        revision = self.session.scalar(
            select(AccessDirectoryState.revision).where(
                AccessDirectoryState.id == "primary", AccessDirectoryState.completed_at.is_not(None)
            )
        )
        if scope is not None:
            scope.revision, scope.revision_read = revision, True
        return revision

    def captures_changed(self, query: HistoricalMappingStabilityQuery, revision: int) -> bool:
        pending = tuple(row for row in query.captures if row.through_revision < revision)
        history = NodeUserMappingHistory
        for offset in range(0, len(pending), 128):
            ranges = union_all(
                *(
                    select(
                        literal(row.end_at, DateTime(timezone=True)).label("end_at"),
                        literal(row.through_revision, BigInteger).label("revision"),
                    )
                    for row in pending[offset : offset + 128]
                )
            ).subquery()
            if (
                self.session.scalar(
                    select(history.id)
                    .join(
                        ranges,
                        and_(
                            history.revision > ranges.c.revision,
                            history.effective_at < ranges.c.end_at,
                        ),
                    )
                    .where(history.node_id == query.node_id, history.revision <= revision)
                    .limit(1)
                )
                is not None
            ):
                return True
        return False

    def current(self, node_id: str, username: str) -> HistoricalMappingValue | None:
        scope = mapping_snapshot_reads(self.session)
        key = (node_id, username)
        if scope is not None and key in scope.current:
            return scope.current[key]
        row = self.session.execute(
            select(
                NodeUserMapping.user_id, NodeUserMapping.confidence, NodeUserMapping.source
            ).where(NodeUserMapping.node_id == node_id, NodeUserMapping.os_username == username)
        ).one_or_none()
        try:
            value = (
                HistoricalMappingValue(user_id=row[0], confidence=row[1], source=row[2])
                if row is not None
                else None
            )
        except ValueError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current mapping metadata is invalid", 503
            ) from None
        if scope is not None and len(scope.current) < MAX_SNAPSHOT_MAPPING_KEYS:
            scope.current[key] = value
        return value

    def projection_heads(
        self, keys: tuple[tuple[str, str], ...]
    ) -> dict[tuple[str, str], MappingProjection]:
        """One bounded current/latest projection per selected key, without a mutable cache."""
        if len(keys) > MAX_HISTORICAL_MAPPING_QUERIES or len(set(keys)) != len(keys):
            raise ValueError("Historical mapping heads require bounded distinct keys")
        if not keys:
            return {}
        if mapping_snapshot_reads(self.session) is not None:
            return {key: MappingProjection(self.latest(*key), self.current(*key)) for key in keys}
        current = {}
        rows = self.session.execute(
            select(
                NodeUserMapping.node_id,
                NodeUserMapping.os_username,
                NodeUserMapping.user_id,
                NodeUserMapping.confidence,
                NodeUserMapping.source,
            ).where(tuple_(NodeUserMapping.node_id, NodeUserMapping.os_username).in_(keys))
        )
        try:
            for node, username, user, confidence, source in rows:
                current[(node, username)] = HistoricalMappingValue(
                    user_id=user, confidence=confidence, source=source
                )
        except ValueError:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Current mapping metadata is invalid", 503
            ) from None
        history = NodeUserMappingHistory
        # Probe both indexes. Revision order alone cannot prove which mapping
        # was last by effective time (including same-timestamp revisions).
        selected = tuple(
            select(
                *history.__table__.c,
                select(history.id)
                .where(history.node_id == node, history.os_username == username)
                .order_by(history.effective_at.desc(), history.revision.desc())
                .limit(1)
                .correlate(None)
                .scalar_subquery()
                .label("last_by_time"),
            )
            .where(history.node_id == node, history.os_username == username)
            .order_by(history.revision.desc())
            .limit(1)
            .subquery()
            for node, username in keys
        )
        projections = {key: MappingProjection(None, current.get(key)) for key in keys}
        for row in self.session.execute(
            union_all(*(select(*branch.c) for branch in selected))
        ).mappings():
            key = row["node_id"], row["os_username"]
            projections[key] = MappingProjection(
                self._entry(dict(row)), current.get(key), row["last_by_time"] == row["id"]
            )
        return projections

    def _snapshot_history(self, node_id: str, username: str) -> tuple[dict[str, Any], ...] | None:
        scope = mapping_snapshot_reads(self.session)
        if scope is None:
            return None
        key = (node_id, username)
        if key in scope.history:
            return scope.history[key]
        if len(scope.history) >= MAX_SNAPSHOT_MAPPING_KEYS:
            return None
        limit = min(MAX_SNAPSHOT_USER_HISTORY, MAX_SNAPSHOT_MAPPING_ROWS - scope.rows)
        if limit <= 0:
            return None
        rows = tuple(
            dict(row)
            for row in self.session.execute(
                select(*NodeUserMappingHistory.__table__.c)
                .where(
                    NodeUserMappingHistory.node_id == node_id,
                    NodeUserMappingHistory.os_username == username,
                )
                .order_by(NodeUserMappingHistory.revision)
                .limit(limit + 1)
            ).mappings()
        )
        # Large histories fall back to the original bounded SQL queries, never
        # to a truncated local history. Only selected rows undergo fingerprint validation.
        scope.history[key] = rows if len(rows) <= limit else None
        if len(rows) <= limit:
            scope.rows += len(rows)
        return scope.history[key]

    @staticmethod
    def _entry(row: dict[str, Any]) -> MappingHistoryEntry:
        try:

            def value(prefix: str) -> HistoricalMappingValue | None:
                if row[prefix + "_user_id"] is None:
                    if (
                        row[prefix + "_confidence"] is not None
                        or row[prefix + "_source"] is not None
                    ):
                        raise ValueError("absent mapping has unexpected metadata")
                    return None
                return HistoricalMappingValue(
                    user_id=row[prefix + "_user_id"],
                    confidence=row[prefix + "_confidence"],
                    source=row[prefix + "_source"],
                )

            entry = MappingHistoryEntry(
                id=row["id"],
                node_id=row["node_id"],
                os_username=row["os_username"],
                revision=row["revision"],
                effective_at=utc(row["effective_at"]),
                event_id=row["event_id"],
                actor_id=row["actor_id"],
                operation_id=row["operation_id"],
                request_id=row["request_id"],
                reason=row["reason"],
                before=value("before"),
                after=value("after"),
                fingerprint=row["fingerprint"],
            )
            if mapping_history_fingerprint(entry) != entry.fingerprint:
                raise ValueError("mapping history fingerprint differs")
            return entry
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Mapping history is inconsistent", 503
            ) from None

    def latest(self, node_id: str, username: str) -> MappingHistoryEntry | None:
        scope = mapping_snapshot_reads(self.session)
        key = (node_id, username)
        if scope is not None and key in scope.latest:
            return scope.latest[key]
        cached = self._snapshot_history(node_id, username)
        if cached is not None:
            value = self._entry(cached[-1]) if cached else None
            assert scope is not None
            scope.latest[key] = value
            return value
        row = (
            self.session.execute(
                select(*NodeUserMappingHistory.__table__.c)
                .where(
                    NodeUserMappingHistory.node_id == node_id,
                    NodeUserMappingHistory.os_username == username,
                )
                .order_by(NodeUserMappingHistory.revision.desc())
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        return self._entry(dict(row)) if row is not None else None

    def covering(
        self, query: HistoricalNodeUserQuery, through_revision: int
    ) -> MappingHistoryEntry | None:
        cached = self._snapshot_history(query.node_id, query.os_username)
        if cached is not None:
            eligible = tuple(
                row
                for row in cached
                if utc(row["effective_at"]) <= min(query.start_at, query.as_of)
                and row["revision"] <= through_revision
            )
            return (
                self._entry(
                    max(eligible, key=lambda row: (utc(row["effective_at"]), row["revision"]))
                )
                if eligible
                else None
            )
        row = (
            self.session.execute(
                select(*NodeUserMappingHistory.__table__.c)
                .where(
                    NodeUserMappingHistory.node_id == query.node_id,
                    NodeUserMappingHistory.os_username == query.os_username,
                    NodeUserMappingHistory.effective_at <= query.start_at,
                    NodeUserMappingHistory.effective_at <= query.as_of,
                    NodeUserMappingHistory.revision <= through_revision,
                )
                .order_by(
                    NodeUserMappingHistory.effective_at.desc(),
                    NodeUserMappingHistory.revision.desc(),
                )
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        return self._entry(dict(row)) if row is not None else None

    def changes(
        self, query: HistoricalNodeUserQuery, through_revision: int
    ) -> tuple[MappingHistoryEntry, ...]:
        cached = self._snapshot_history(query.node_id, query.os_username)
        if cached is not None:
            selected = sorted(
                (
                    row
                    for row in cached
                    if query.start_at < utc(row["effective_at"]) < query.end_at
                    and utc(row["effective_at"]) <= query.as_of
                    and row["revision"] <= through_revision
                ),
                key=lambda row: (utc(row["effective_at"]), row["revision"]),
            )
            if len(selected) > MAX_MAPPING_HISTORY_CHANGES:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Mapping history window exceeds its budget", 503
                )
            return tuple(self._entry(row) for row in selected)
        rows = self.session.execute(
            select(*NodeUserMappingHistory.__table__.c)
            .where(
                NodeUserMappingHistory.node_id == query.node_id,
                NodeUserMappingHistory.os_username == query.os_username,
                NodeUserMappingHistory.effective_at > query.start_at,
                NodeUserMappingHistory.effective_at < query.end_at,
                NodeUserMappingHistory.effective_at <= query.as_of,
                NodeUserMappingHistory.revision <= through_revision,
            )
            .order_by(NodeUserMappingHistory.effective_at, NodeUserMappingHistory.revision)
            .limit(MAX_MAPPING_HISTORY_CHANGES + 1)
        ).mappings()
        result = tuple(self._entry(dict(row)) for row in rows)
        if len(result) > MAX_MAPPING_HISTORY_CHANGES:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Mapping history window exceeds its budget", 503
            )
        return result

    def append(self, entry: MappingHistoryEntry) -> None:
        values = {
            key: str(getattr(entry, key))
            for key in (
                "id",
                "event_id",
                "actor_id",
                "operation_id",
                "request_id",
                "reason",
                "node_id",
                "os_username",
                "fingerprint",
            )
        }
        fields: dict[str, Any] = {
            **values,
            "revision": entry.revision,
            "effective_at": entry.effective_at,
        }
        for prefix, item in (("before", entry.before), ("after", entry.after)):
            fields.update(
                {
                    prefix + "_user_id": str(item.user_id) if item else None,
                    prefix + "_confidence": item.confidence if item else None,
                    prefix + "_source": item.source if item else None,
                }
            )
        self.session.add(NodeUserMappingHistory(**fields))
