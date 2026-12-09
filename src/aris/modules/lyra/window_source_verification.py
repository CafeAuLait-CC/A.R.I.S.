"""Bounded source reads in one PostgreSQL snapshot, reusing the parent when needed."""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Event
from time import monotonic

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from aris.core.commands.budgets import transaction_budget
from aris.core.contracts import DomainError
from aris.modules.lyra.coverage_schemas import StoredProcessingCoverage
from aris.modules.lyra.coverage_service import ProcessingCoverageService
from aris.modules.lyra.ledger_segment_decode import segment_decoding_scope
from aris.modules.lyra.trace_metadata_scope import trace_metadata_scope
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import WindowManifestSelection

PARALLEL_MANIFEST_THRESHOLD = 32
SOURCE_WORKERS = 4
SOURCE_GROUP_SIZE = 32
SOURCE_VERIFICATION_LOCK = 0x4152495356524659


def parallel_window_manifests(
    parent: Session,
    sessions: sessionmaker[Session],
    coverage: ProcessingCoverageService,
    selections: tuple[WindowManifestSelection, ...],
    deadline: float,
) -> tuple[StoredProcessingCoverage, ...]:
    if parent.get_bind().dialect.name != "postgresql" or coverage.sessions is not sessions:
        raise ValueError("Parallel source verification requires one PostgreSQL session factory")
    modes = parent.execute(
        text(
            "SELECT current_setting('transaction_isolation'), "
            "current_setting('transaction_read_only')"
        )
    ).one()
    if modes != ("repeatable read", "on"):
        raise ValueError("Parallel source verification requires a read-only repeatable snapshot")
    if not parent.scalar(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": SOURCE_VERIFICATION_LOCK}
    ):
        raise DomainError(
            "RETRYABLE_DATABASE_ERROR", "Another source verification owns the read capacity", 503
        )
    capacity = parent.execute(
        text(
            "SELECT current_setting('max_connections')::int"
            "-current_setting('superuser_reserved_connections')::int"
            "-current_setting('reserved_connections')::int"
            "-(SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend'"
            " OR (backend_type IS NULL AND usename IS NOT NULL))-3"
        )
    ).scalar_one()
    workers = min(SOURCE_WORKERS, max(0, capacity))
    UsageWindowRepository(parent).check_manifest_bytes(selections)
    stop = Event()

    def check() -> None:
        if stop.is_set() or monotonic() >= deadline:
            raise DomainError(
                "RETRYABLE_DATABASE_ERROR", "Parallel source verification budget exceeded", 503
            )

    def verify(
        db: Session, values: tuple[WindowManifestSelection, ...]
    ) -> tuple[StoredProcessingCoverage, ...]:
        result = []
        with (
            coverage.identities.snapshot_read_scope(db),
            segment_decoding_scope(db, reuse_queries=True),
        ):
            for start in range(0, len(values), SOURCE_GROUP_SIZE):
                check()
                with trace_metadata_scope(db):
                    for selection in values[start : start + SOURCE_GROUP_SIZE]:
                        check()
                        value = coverage.reverify_in_transaction(db, selection.id)
                        if value.fingerprint != selection.fingerprint:
                            raise DomainError(
                                "CONFLICT", "Selected window manifest fingerprint differs", 409
                            )
                        result.append(value)
        check()
        return tuple(result)

    def group(values: tuple[WindowManifestSelection, ...]) -> tuple[StoredProcessingCoverage, ...]:
        check()
        with sessions() as db:
            # Import before any data query or budget SELECT establishes a different snapshot.
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            db.execute(text("SET TRANSACTION SNAPSHOT '" + snapshot + "'"))
            transaction_budget(db, 100, 1000, max(1, int((deadline - monotonic()) * 1000)))
            return verify(db, values)

    found = {}
    if workers < 2:
        # This transaction already has a connection and a stable snapshot.
        # Keep the same source checks and deadline without borrowing new slots.
        for value in verify(parent, selections):
            found[value.analysis.request.id] = value
    else:
        snapshot = parent.scalar(text("SELECT pg_export_snapshot()"))
        if (
            not isinstance(snapshot, str)
            or re.fullmatch(r"[A-Fa-f0-9]+-[A-Fa-f0-9]+-[A-Fa-f0-9]+", snapshot) is None
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Exported source snapshot is invalid", 503)
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="lyra-source-check"
        ) as pool:
            pending = [
                pool.submit(group, selections[start : start + SOURCE_GROUP_SIZE])
                for start in range(0, len(selections), SOURCE_GROUP_SIZE)
            ]
            try:
                for future in as_completed(pending):
                    check()
                    for value in future.result():
                        found[value.analysis.request.id] = value
            finally:
                stop.set()
                for future in pending:
                    future.cancel()
    if set(found) != {selection.id for selection in selections} or len(found) != len(selections):
        raise DomainError("CONFLICT", "Parallel source verification omitted a selected input", 409)
    return tuple(found[selection.id] for selection in selections)
