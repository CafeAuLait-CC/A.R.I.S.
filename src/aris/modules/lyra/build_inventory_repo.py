"""Positive evidence from a live, previously sealed, immutable build snapshot."""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from threading import Lock
from uuid import UUID

from sqlalchemy import JSON, LargeBinary, String, cast, func, literal, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from aris.core.time import utc
from aris.modules.lyra.build_seal_schemas import CompletedBuildSeal
from aris.modules.lyra.coverage_build_repo import BUILD_READ_BATCH
from aris.modules.lyra.coverage_build_schemas import StoredCoverageBuild
from aris.modules.lyra.models import CompletedBuildSealRow, UsageWindowSnapshotRow
from aris.modules.lyra.trace_consumer_schemas import canonical_trace
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import (
    MAX_WINDOW_SNAPSHOT_BYTES,
    CaptureUsageWindow,
    WindowManifestSelection,
)

_DOMAIN = b"aris.lyra.trace.consumer.usage_window_snapshot\x00"


@dataclass(frozen=True)
class _WindowIndex:
    id: UUID
    fingerprint: str
    node_id: str
    owner_id: str | None
    start_at: datetime
    end_at: datetime
    created_at: datetime
    event_id: str


@dataclass(frozen=True)
class LiveBuildBinding:
    index: _WindowIndex
    request_hash: str

    def matches(self, plan: StoredCoverageBuild, seal: CompletedBuildSeal) -> bool:
        query = plan.request.query
        if (
            self.index.id != plan.window_id
            or self.index.fingerprint != seal.snapshot_fingerprint
            or self.index.node_id != query.node_id
            or self.index.owner_id != (str(query.owner_id) if query.owner_id else None)
            or (self.index.start_at, self.index.end_at) != (query.start_at, query.end_at)
            or (seal.plan_id, seal.plan_fingerprint, seal.node_id, seal.snapshot_id)
            != (plan.request.id, plan.fingerprint, self.index.node_id, plan.window_id)
            or (seal.first_revision, seal.through_revision)
            != (plan.start_revision + 1, plan.target_revision)
        ):
            return False
        request = CaptureUsageWindow(
            id=plan.window_id,
            query=query,
            expected_configuration_fingerprint=plan.configuration.fingerprint,
            expected_source_fingerprint=plan.source.fingerprint,
            ledger=plan.request.ledger,
            prefix_checkpoint=plan.request.prefix_checkpoint,
            manifests=tuple(
                WindowManifestSelection(id=p.manifest_id, fingerprint=p.manifest_fingerprint)
                for p in seal.proofs
            ),
        )
        return sha256(canonical_trace(request).encode()).hexdigest() == self.request_hash


# This cache contains only request digests from bodies checked against their original
# content address. Live row identity and seal proofs are independently read each time.
_verified: OrderedDict[tuple[Engine | Connection, _WindowIndex], str] = OrderedDict()
_lock = Lock()


class BuildInventoryRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def live_sealed_bindings(self, ids: tuple[UUID, ...]) -> dict[UUID, LiveBuildBinding]:
        if not ids:
            return {}
        if len(ids) > BUILD_READ_BATCH or len(set(ids)) != len(ids):
            raise ValueError("Select a bounded batch of distinct build snapshots")
        w = UsageWindowSnapshotRow

        def live_ids(selected: tuple[UUID, ...]) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
            return (w.id.in_(tuple(map(str, selected))), UsageWindowRepository.available_detail())

        indexed = self.db.execute(
            select(
                w.id,
                w.fingerprint,
                w.node_id,
                w.owner_id,
                w.start_at,
                w.end_at,
                w.created_at,
                w.event_id,
            )
            .join(CompletedBuildSealRow, CompletedBuildSealRow.snapshot_id == w.id)
            .where(*live_ids(ids))
        )
        result = {}
        missing = {}
        bind = self.db.get_bind()
        for row in indexed:
            index = _WindowIndex(
                UUID(row.id),
                row.fingerprint,
                row.node_id,
                row.owner_id,
                utc(row.start_at),
                utc(row.end_at),
                utc(row.created_at),
                row.event_id,
            )
            key = bind, index
            with _lock:
                digest = _verified.get(key)
                if digest is not None:
                    _verified.move_to_end(key)
            if digest is None:
                missing[index.id] = index
            else:
                result[index.id] = LiveBuildBinding(index, digest)
        if not missing:
            return result
        raw = w.canonical_snapshot
        # Only the top-level fingerprint precedes the request in the canonical format.
        # The original content hash includes the domain prefix and excludes this field.
        marker = literal(',"fingerprint":"') + w.fingerprint + literal('","request":')
        unsigned = func.replace(raw, marker, ',"request":')
        if self.db.get_bind().dialect.name == "postgresql":
            size = func.octet_length(raw)
            body_hash = func.encode(
                func.sha256(literal(_DOMAIN).op("||")(func.convert_to(unsigned, "UTF8"))), "hex"
            )
            request = func.json_extract_path_text(cast(raw, JSON), "request")
            request_hash = func.encode(func.sha256(func.convert_to(request, "UTF8")), "hex")
        else:
            size = func.length(cast(raw, LargeBinary))
            body_hash = func.aris_sha256(literal(_DOMAIN.decode()) + cast(unsigned, String))
            request_hash = func.aris_sha256(func.json_extract(raw, "$.request"))
        rows = self.db.execute(
            select(
                w.id,
                func.substr(raw, 1, 256),
                body_hash,
                request_hash,
            ).where(*live_ids(tuple(missing)), size.between(1, MAX_WINDOW_SNAPSHOT_BYTES))
        )
        for id, body_prefix, body_hash, request_hash in rows:
            index = missing[UUID(id)]
            # Only the ordinary immutable canonical header qualifies. Equivalent encodings
            # and any mismatch are left to the original full verifier in the same transaction.
            stamp = index.created_at.isoformat().replace("+00:00", "Z")
            prefix = (
                f'{{"created_at":"{stamp}","event_id":"{index.event_id}",'
                f'"fingerprint":"{index.fingerprint}","request":'
            )
            if (
                body_hash != index.fingerprint
                or not body_prefix.startswith(prefix)
                or not request_hash
            ):
                continue
            result[index.id] = LiveBuildBinding(index, request_hash)
            with _lock:
                _verified[bind, index] = request_hash
                _verified.move_to_end((bind, index))
                if len(_verified) > 128:
                    _verified.popitem(last=False)
        return result
