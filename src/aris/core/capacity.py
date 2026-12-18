"""Bounded, read-only PostgreSQL size snapshots. No domain rows or payloads."""

from hashlib import sha256
from typing import Literal, Self

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import Engine, text

from aris.core.contracts import Contract
from aris.core.time import utc

MAX_RELATIONS = 512


class RelationSize(Contract):
    oid: int = Field(gt=0, strict=True)
    name: str = Field(min_length=1, max_length=63)
    total_bytes: int = Field(ge=0, strict=True)
    index_bytes: int = Field(ge=0, strict=True)


class CapacitySnapshot(Contract):
    kind: Literal["postgresql_physical_sizes_v1"] = "postgresql_physical_sizes_v1"
    read_only: Literal[True] = True
    measured_at: AwareDatetime
    scope_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    database_bytes: int = Field(ge=0, strict=True)
    schema_bytes: int = Field(ge=0, strict=True)
    relations: tuple[RelationSize, ...] = Field(max_length=MAX_RELATIONS)

    @model_validator(mode="after")
    def check_inventory(self) -> Self:
        if (
            len({r.oid for r in self.relations}) != len(self.relations)
            or len({r.name for r in self.relations}) != len(self.relations)
            or sum(r.total_bytes for r in self.relations) != self.schema_bytes
            or any(r.index_bytes > r.total_bytes for r in self.relations)
        ):
            raise ValueError("Inconsistent capacity inventory")
        return self


class RelationDelta(Contract):
    name: str
    previous_name: str | None = None
    change: Literal["resized", "added", "removed", "renamed"]
    total_bytes_delta: int
    index_bytes_delta: int


class CapacityChange(Contract):
    since: AwareDatetime
    elapsed_seconds: float = Field(gt=0)
    database_bytes_delta: int
    schema_bytes_delta: int
    relation_changes: tuple[RelationDelta, ...] = Field(max_length=2 * MAX_RELATIONS)


class CapacityReport(Contract):
    snapshot: CapacitySnapshot
    comparison: CapacityChange | None = None


def measure_capacity(engine: Engine) -> CapacitySnapshot:
    """Physical sizes observed during the read, including indexes and TOAST.

    Database size covers all schemas. No estimate of reclaimable bytes is implied.
    An account without cluster identity access can measure but cannot compare.
    """
    if engine.dialect.name != "postgresql":
        raise ValueError("Physical sizes require PostgreSQL")
    with engine.begin() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        db.execute(text("SET LOCAL lock_timeout = '250ms'"))
        db.execute(text("SET LOCAL statement_timeout = '3s'"))
        identity = db.execute(
            text("""
            SELECT CASE WHEN has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE')
                        THEN (pg_catalog.pg_control_system()).system_identifier::text END,
                   d.oid, n.oid, pg_database_size(d.oid)
            FROM pg_catalog.pg_database d, pg_catalog.pg_namespace n
            WHERE d.datname=current_database() AND n.nspname=current_schema()
        """)
        ).one()
        rows = (
            db.execute(
                text("""
            SELECT relid AS oid, relname AS name,
                   pg_total_relation_size(relid) AS total_bytes,
                   pg_indexes_size(relid) AS index_bytes
            FROM pg_catalog.pg_stat_user_tables
            WHERE schemaname=current_schema()
            ORDER BY relid LIMIT :bound
        """),
                {"bound": MAX_RELATIONS + 1},
            )
            .mappings()
            .all()
        )
        measured_at = db.scalar(text("SELECT clock_timestamp()"))
    if len(rows) > MAX_RELATIONS:
        raise ValueError("Too many relations for a bounded capacity snapshot")
    scope = None
    if identity[0] is not None:
        scope = sha256(f"{identity[0]}/{identity[1]}/{identity[2]}".encode()).hexdigest()
    relations = tuple(
        sorted(
            (RelationSize.model_validate(dict(row)) for row in rows),
            key=lambda r: (-r.total_bytes, r.name),
        )
    )
    return CapacitySnapshot(
        measured_at=utc(measured_at),
        scope_sha256=scope,
        database_bytes=identity[3],
        schema_bytes=sum(r.total_bytes for r in relations),
        relations=relations,
    )


def compare_capacity(before: CapacitySnapshot, after: CapacitySnapshot) -> CapacityChange:
    """Compare by relation identity, including replacement of a same-named table."""
    if before.scope_sha256 is None or before.scope_sha256 != after.scope_sha256:
        raise ValueError("Capacity comparison requires the same verified database and schema")
    seconds = (utc(after.measured_at) - utc(before.measured_at)).total_seconds()
    if seconds <= 0:
        raise ValueError("Expected a strictly earlier snapshot")
    old = {r.oid: r for r in before.relations}
    current = {r.oid: r for r in after.relations}
    changes = []
    for oid in sorted(old.keys() | current.keys()):
        a, b = old.get(oid), current.get(oid)
        if a == b:
            continue
        if a is None:
            assert b is not None
            changes.append(
                RelationDelta(
                    name=b.name,
                    change="added",
                    total_bytes_delta=b.total_bytes,
                    index_bytes_delta=b.index_bytes,
                )
            )
        elif b is None:
            changes.append(
                RelationDelta(
                    name=a.name,
                    change="removed",
                    total_bytes_delta=-a.total_bytes,
                    index_bytes_delta=-a.index_bytes,
                )
            )
        else:
            renamed = a.name != b.name
            changes.append(
                RelationDelta(
                    name=b.name,
                    previous_name=a.name if renamed else None,
                    change="renamed" if renamed else "resized",
                    total_bytes_delta=b.total_bytes - a.total_bytes,
                    index_bytes_delta=b.index_bytes - a.index_bytes,
                )
            )
    return CapacityChange(
        since=before.measured_at,
        elapsed_seconds=seconds,
        database_bytes_delta=after.database_bytes - before.database_bytes,
        schema_bytes_delta=after.schema_bytes - before.schema_bytes,
        relation_changes=tuple(
            sorted(changes, key=lambda r: (-abs(r.total_bytes_delta), r.name, r.change))
        ),
    )
