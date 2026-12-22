"""Queries and guarded rolling progress of a stable residency layout."""

import hashlib
import json

from sqlalchemy import LargeBinary, cast, func, select, text, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.models import StableRecordingLinkRow, StableWindowPlanRow
from aris.modules.lyra.stable_window_plan_schemas import (
    MAX_STABLE_PLAN_BYTES,
    StoredStableWindowPlan,
)
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


class StableWindowPlanRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock(self, key: str) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            value = int.from_bytes(
                hashlib.sha256(b"aris.lyra.stable_plan.lock\x00" + key.encode()).digest()[:8],
                signed=True,
            )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": value})

    def try_lock(self, key: str) -> bool:
        if self.session.get_bind().dialect.name != "postgresql":
            return True
        value = int.from_bytes(
            hashlib.sha256(b"aris.lyra.stable_plan.lock\x00" + key.encode()).digest()[:8],
            signed=True,
        )
        return bool(
            self.session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": value})
        )

    @staticmethod
    def _fields(value: StoredStableWindowPlan) -> dict[str, object]:
        run = value.witness.parent_run
        return dict(
            key=value.key,
            configuration_fingerprint=value.configuration.fingerprint,
            method_fingerprint=value.method.fingerprint,
            consumer_id=value.witness.consumer_id,
            node_id=run.first.node_id,
            run_id=run.id,
            canonical_origin=canonical_trace(value.origin),
            event_id=str(value.event_id),
            created_at=value.created_at,
            version=value.version,
            next_window=value.next_window,
            record_revision=value.witness.consumer_revision,
            observed_intervals=run.intervals,
            planned_windows=value.page.total_planned_windows,
            closed=value.witness.state_at_record == "closed",
            updated_at=value.updated_at,
            canonical_plan=canonical_trace(value),
            fingerprint=value.fingerprint,
        )

    def for_run(self, node_id: str, consumer_id: str, run_id: str) -> StoredStableWindowPlan | None:
        row = StableWindowPlanRow
        keys = tuple(
            self.session.scalars(
                select(row.key)
                .where(row.node_id == node_id, row.consumer_id == consumer_id, row.run_id == run_id)
                .limit(2)
            )
        )
        # An ambiguous layout cannot prove a unique continuation.
        return self.get(keys[0]) if len(keys) == 1 else None

    def recorded_operation(self, key: str) -> str | None:
        return self.session.scalar(
            select(StableRecordingLinkRow.operation_id).where(
                StableRecordingLinkRow.window_key == key
            )
        )

    def get(self, key: str) -> StoredStableWindowPlan | None:
        return self.get_many((key,)).get(key)

    def get_many(
        self, keys: tuple[str, ...], *, max_bytes: int | None = None
    ) -> dict[str, StoredStableWindowPlan]:
        if len(keys) > 64 or len(set(keys)) != len(keys):
            raise ValueError("Stable plan reads require up to 64 distinct keys")
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
            raise ValueError("Stable plan body budget must be nonnegative")
        if not keys:
            return {}
        body = StableWindowPlanRow.canonical_plan
        size = (
            func.octet_length(body)
            if self.session.get_bind().dialect.name == "postgresql"
            else func.length(cast(body, LargeBinary))
        )
        metadata = {
            key: (length, version)
            for key, length, version in self.session.execute(
                select(StableWindowPlanRow.key, size, StableWindowPlanRow.version).where(
                    StableWindowPlanRow.key.in_(keys)
                )
            )
        }
        if any(not 1 <= length <= MAX_STABLE_PLAN_BYTES for length, _ in metadata.values()):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stable plan exceeds its storage budget", 503
            )
        if max_bytes is not None and sum(length for length, _ in metadata.values()) > max_bytes:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stable source inventory exceeds its byte budget", 503
            )
        rows = (
            self.session.execute(
                select(*StableWindowPlanRow.__table__.c).where(
                    StableWindowPlanRow.key.in_(metadata), size.between(1, MAX_STABLE_PLAN_BYTES)
                )
            )
            .mappings()
            .all()
        )
        if len(rows) != len(metadata) or any(
            row["version"] != metadata[row["key"]][1] for row in rows
        ):
            raise DomainError("CONFLICT", "Stable plans changed during their read", 409)
        return {row["key"]: self._decode(row) for row in rows}

    @classmethod
    def _decode(cls, row: RowMapping) -> StoredStableWindowPlan:
        try:
            value = StoredStableWindowPlan.model_validate(json.loads(row["canonical_plan"]))
            expected = cls._fields(value)
            if any(
                expected[name] != (utc(actual) if name in {"created_at", "updated_at"} else actual)
                for name, actual in row.items()
            ):
                raise ValueError("stable plan metadata differs from its fixed body")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stable plan is inconsistent", 503
            ) from None

    def append(self, value: StoredStableWindowPlan) -> None:
        self.session.add(StableWindowPlanRow(**self._fields(value)))

    def update(self, value: StoredStableWindowPlan) -> None:
        changed = self.session.execute(
            update(StableWindowPlanRow)
            .where(
                StableWindowPlanRow.key == value.key,
                StableWindowPlanRow.version == value.version - 1,
            )
            .values(**self._fields(value))
            .returning(StableWindowPlanRow.key)
        ).scalar_one_or_none()
        if changed is None:
            raise DomainError("CONFLICT", "Stable plan version changed", 409)
