"""Serialize new pending raw-source references with a finite retirement operation."""

from sqlalchemy.orm import Session

from aris.modules.lyra.retention_repo import RetentionRepository
from aris.modules.vega.archive_guard_service import protect_archive_sources_in_transaction
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


def protect_pending_recording_in_transaction(db: Session) -> None:
    RetentionRepository(db).lock_pending_sources(shared=True)


def require_pending_source_in_transaction(
    db: Session, source: UsageArchiveHeadQuery, first_seq: int
) -> None:
    if type(first_seq) is not int or first_seq < 1:
        raise ValueError("Pending recording requires a positive original sequence")
    protect_pending_recording_in_transaction(db)
    # A row lock also invalidates a stale RR snapshot after it waited for a
    # retirement. A metadata-only read could still see the pre-retirement row.
    protect_archive_sources_in_transaction(db, source, after_seq=first_seq - 1)


def lock_pending_recording_retirement_in_transaction(db: Session) -> None:
    RetentionRepository(db).lock_pending_sources(shared=False)
