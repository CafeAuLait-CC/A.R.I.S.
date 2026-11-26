"""Private append-only source steps plus one compare-and-swap stream cursor."""

import hashlib
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.modules.lyra.coverage_fragment_repo import CoverageFragmentRepository
from aris.modules.lyra.coverage_stream_models import CoverageStreamRow, CoverageStreamStepRow
from aris.modules.lyra.coverage_stream_schemas import (
    MAX_STREAM_PLAN_BYTES,
    MAX_STREAM_STEP_BYTES,
    CoverageStreamState,
    StoredCoverageStream,
    StoredCoverageStreamStep,
    StreamFragmentReference,
    initial_stream_position,
)
from aris.modules.lyra.trace_consumer_schemas import canonical_trace


def inconsistent_stream() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Stored incremental coverage is inconsistent", 503)


class CoverageStreamRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def lock(self, id: UUID) -> None:
        if self.session.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(b"aris.lyra.coverage.stream\x00" + id.bytes).digest()[:8],
                signed=True,
            )
            self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def get(self, id: UUID) -> CoverageStreamState | None:
        table = CoverageStreamRow.__table__
        row = (
            self.session.execute(select(*table.c).where(table.c.id == str(id)))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        try:
            raw = row["canonical_plan"]
            if len(raw.encode()) > MAX_STREAM_PLAN_BYTES:
                raise ValueError("oversized stream")
            plan = StoredCoverageStream.model_validate_json(raw)
            if canonical_trace(plan) != raw or (
                str(plan.request.id),
                str(plan.event_id),
                plan.request.query.node_id,
                plan.configuration.trace.consumer_id,
                plan.request.query.start_at,
                plan.request.query.end_at,
                plan.created_at,
                plan.fingerprint,
            ) != (
                row["id"],
                row["event_id"],
                row["node_id"],
                row["consumer_id"],
                utc(row["start_at"]),
                utc(row["end_at"]),
                utc(row["created_at"]),
                row["fingerprint"],
            ):
                raise ValueError("stream metadata differs")
            if row["revision"] == 0:
                if row["last_step_id"] is not None:
                    raise ValueError("empty stream points to a step")
                position = initial_stream_position(plan)
            else:
                step = self.step(UUID(row["last_step_id"]))
                if (
                    step is None
                    or step.request.stream_id != id
                    or step.before.revision + 1 != row["revision"]
                ):
                    raise ValueError("stream journal head differs")
                position = step.position()
            return CoverageStreamState(plan=plan, position=position)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent_stream() from None

    def step(self, id: UUID) -> StoredCoverageStreamStep | None:
        table = CoverageStreamStepRow.__table__
        row = (
            self.session.execute(select(*table.c).where(table.c.id == str(id)))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        try:
            raw = row["canonical_step"]
            if len(raw.encode()) > MAX_STREAM_STEP_BYTES:
                raise ValueError("oversized step")
            step = StoredCoverageStreamStep.model_validate_json(raw)
            if canonical_trace(step) != raw or (
                str(step.request.id),
                str(step.request.stream_id),
                str(step.event_id),
                step.before.revision + 1,
                str(step.fragment.id) if step.fragment else None,
                step.created_at,
                step.fingerprint,
            ) != (
                row["id"],
                row["stream_id"],
                row["event_id"],
                row["revision"],
                row["fragment_id"],
                utc(row["created_at"]),
                row["fingerprint"],
            ):
                raise ValueError("step metadata differs")
            if step.fragment is not None:
                fragment = CoverageFragmentRepository(self.session).get(step.fragment.id)
                if fragment is None or StreamFragmentReference.of(fragment) != step.fragment:
                    raise ValueError("step fragment differs")
            return step
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent_stream() from None

    def append_plan(self, value: StoredCoverageStream) -> None:
        self.session.add(
            CoverageStreamRow(
                id=str(value.request.id),
                event_id=str(value.event_id),
                node_id=value.request.query.node_id,
                consumer_id=value.configuration.trace.consumer_id,
                start_at=value.request.query.start_at,
                end_at=value.request.query.end_at,
                created_at=value.created_at,
                fingerprint=value.fingerprint,
                canonical_plan=canonical_trace(value),
                revision=0,
                last_step_id=None,
            )
        )

    def append_step(self, value: StoredCoverageStreamStep) -> None:
        self.session.add(
            CoverageStreamStepRow(
                id=str(value.request.id),
                stream_id=str(value.request.stream_id),
                event_id=str(value.event_id),
                revision=value.before.revision + 1,
                fragment_id=str(value.fragment.id) if value.fragment else None,
                created_at=value.created_at,
                fingerprint=value.fingerprint,
                canonical_step=canonical_trace(value),
            )
        )
        self.session.flush()
        statement = (
            update(CoverageStreamRow)
            .where(
                CoverageStreamRow.id == str(value.request.stream_id),
                CoverageStreamRow.revision == value.before.revision,
                CoverageStreamRow.last_step_id
                == (str(value.before.last_step.id) if value.before.last_step else None),
            )
            .values(revision=value.before.revision + 1, last_step_id=str(value.request.id))
            .returning(CoverageStreamRow.id)
        )
        if self.session.scalar(statement) is None:
            raise DomainError("CONFLICT", "Coverage stream advanced; refresh its progress", 409)
