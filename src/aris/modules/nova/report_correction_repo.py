"""Nova-owned correction work; every publication keeps its original closed week."""

import hashlib
import json
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.core.scheduler.schemas import canonical
from aris.core.time import utc
from aris.modules.nova.coverage_schedule_schemas import schedule_canonical
from aris.modules.nova.report_correction_models import ReportCorrectionWorkRow, ReportPublicationRow
from aris.modules.nova.report_correction_schemas import (
    MAX_CORRECTION_JOBS_PER_REPORT,
    MAX_CORRECTION_PUBLICATION_BYTES,
    ReportCorrectionRequest,
    ReportCorrectionWork,
    StoredReportPublication,
)


def inconsistent() -> DomainError:
    return DomainError("DEPENDENCY_UNAVAILABLE", "Stored report correction is inconsistent", 503)


class ReportPublicationRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def lock(self, original_id: UUID) -> None:
        if self.db.get_bind().dialect.name == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(b"aris.nova.report-publication\x00" + original_id.bytes).digest()[
                    :8
                ],
                signed=True,
            )
            self.db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        elif self.db.get_bind().dialect.name != "sqlite":
            raise RuntimeError("unsupported reporting correction database")

    @staticmethod
    def metadata(value: StoredReportPublication) -> dict[str, str | int | None]:
        return {
            "id": str(value.id),
            "namespace": value.namespace.namespace,
            "plan_id": str(value.request.plan_id),
            "original_report_id": str(value.request.original.id),
            "original_fingerprint": value.request.original.fingerprint,
            "definition_fingerprint": value.definition_fingerprint,
            "revision": value.revision,
            "previous_id": str(value.request.expected_current.id)
            if value.request.expected_current
            else None,
            "command_id": str(value.command_id),
            "published_by": str(value.published_by),
            "node_id": value.report.query.node_id,
            "fingerprint": value.fingerprint,
        }

    @classmethod
    def decode(cls, row: RowMapping | None) -> StoredReportPublication | None:
        if row is None:
            return None
        try:
            raw = row["canonical_publication"]
            if len(raw.encode()) > MAX_CORRECTION_PUBLICATION_BYTES:
                raise ValueError("oversized publication")
            value = StoredReportPublication.model_validate_json(raw)
            if (
                schedule_canonical(value) != raw
                or any(row[key] != item for key, item in cls.metadata(value).items())
                or utc(row["published_at"]) != value.published_at
                or row["week"] != value.week
            ):
                raise ValueError("publication metadata differs")
            return value
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent() from None

    def current(self, original_id: UUID) -> StoredReportPublication | None:
        row = ReportPublicationRow
        return self.decode(
            self.db.execute(
                select(*row.__table__.c)
                .where(row.original_report_id == str(original_id))
                .order_by(row.revision.desc())
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )

    def exact(self, original_id: UUID, id: UUID) -> StoredReportPublication | None:
        row = ReportPublicationRow
        return self.decode(
            self.db.execute(
                select(*row.__table__.c).where(
                    row.original_report_id == str(original_id),
                    row.id == str(id),
                )
            )
            .mappings()
            .one_or_none()
        )

    def command(self, command_id: UUID) -> StoredReportPublication | None:
        row = ReportPublicationRow
        return self.decode(
            self.db.execute(select(*row.__table__.c).where(row.command_id == str(command_id)))
            .mappings()
            .one_or_none()
        )

    def current_many(self, ids: tuple[UUID, ...]) -> dict[UUID, StoredReportPublication]:
        if not 1 <= len(ids) <= 33 or len(set(ids)) != len(ids):
            raise ValueError("Report selection batch requires at most 33 unique originals")
        row = ReportPublicationRow
        latest = (
            select(row.original_report_id, func.max(row.revision).label("revision"))
            .where(row.original_report_id.in_(tuple(str(id) for id in ids)))
            .group_by(row.original_report_id)
            .subquery()
        )
        values = tuple(
            self.decode(value)
            for value in self.db.execute(
                select(*row.__table__.c).join(
                    latest,
                    (row.original_report_id == latest.c.original_report_id)
                    & (row.revision == latest.c.revision),
                )
            ).mappings()
        )
        return {value.request.original.id: value for value in values if value is not None}

    def page(
        self, original_id: UUID, before: int | None, limit: int
    ) -> tuple[StoredReportPublication, ...]:
        row = ReportPublicationRow
        query = select(*row.__table__.c).where(row.original_report_id == str(original_id))
        if before is not None:
            query = query.where(row.revision < before)
        values = tuple(
            self.decode(value)
            for value in self.db.execute(
                query.order_by(row.revision.desc()).limit(limit + 1)
            ).mappings()
        )
        return tuple(value for value in values if value is not None)

    def insert(self, value: StoredReportPublication) -> bool:
        dialect = self.db.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError("unsupported reporting correction database")
        create = pg_insert if dialect == "postgresql" else sqlite_insert
        return (
            self.db.scalar(
                create(ReportPublicationRow)
                .values(
                    **self.metadata(value),
                    week=value.week,
                    published_at=value.published_at,
                    canonical_publication=schedule_canonical(value),
                )
                .on_conflict_do_nothing(index_elements=["command_id"])
                .returning(ReportPublicationRow.id)
            )
            is not None
        )


class ReportCorrectionWorkRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def request_metadata(value: ReportCorrectionRequest) -> dict[str, str]:
        return {
            "id": str(value.id),
            "namespace": value.namespace.namespace,
            "node_id": value.node_id,
            "plan_id": str(value.plan_id),
            "original_report_id": str(value.original.id),
            "revision_id": str(value.revision_id),
            "command_id": str(value.command_id),
            "prepared_by": str(value.prepared_by),
            "request_fingerprint": value.fingerprint,
        }

    @classmethod
    def decode(cls, row: RowMapping | None) -> ReportCorrectionWork | None:
        if row is None:
            return None
        try:
            raw, progress = row["canonical_request"], row["canonical_progress"]
            if max(len(raw.encode()), len(progress.encode())) > 8192:
                raise ValueError("oversized work")
            request = ReportCorrectionRequest.model_validate_json(raw)
            content = json.loads(progress)
            if (
                schedule_canonical(request) != raw
                or canonical(content) != progress
                or any(row[k] != v for k, v in cls.request_metadata(request).items())
                or row["day"] != request.day
            ):
                raise ValueError("work metadata differs")
            return ReportCorrectionWork(
                request=request,
                state=row["state"],
                stage=row["stage"],
                created_at=utc(row["created_at"]),
                updated_at=utc(row["updated_at"]),
                available_at=utc(row["available_at"]) if row["available_at"] is not None else None,
                lease_token=row["lease_token"],
                lease_expires_at=utc(row["lease_expires_at"])
                if row["lease_expires_at"] is not None
                else None,
                attempts=row["attempts"],
                consecutive_failures=row["consecutive_failures"],
                steps=row["steps"],
                reason=row["reason"],
                verified_fingerprint=row["verified_fingerprint"],
                candidate_fingerprint=row["candidate_fingerprint"],
                progress=content,
            )
        except (ValueError, TypeError, KeyError, RecursionError):
            raise inconsistent() from None

    def get(self, id: UUID, *, lock: bool = False) -> ReportCorrectionWork | None:
        row = ReportCorrectionWorkRow
        query = select(*row.__table__.c).where(row.id == str(id))
        return self.decode(
            self.db.execute(query.with_for_update() if lock else query).mappings().one_or_none()
        )

    def command(self, id: UUID) -> ReportCorrectionWork | None:
        row = ReportCorrectionWorkRow
        return self.decode(
            self.db.execute(select(*row.__table__.c).where(row.command_id == str(id)))
            .mappings()
            .one_or_none()
        )

    def for_report(
        self, namespace: str | None, original_id: UUID
    ) -> tuple[ReportCorrectionWork, ...]:
        row = ReportCorrectionWorkRow
        query = select(*row.__table__.c).where(row.original_report_id == str(original_id))
        if namespace is not None:
            query = query.where(row.namespace == namespace)
        values = tuple(
            self.decode(item)
            for item in self.db.execute(
                query.order_by(row.created_at, row.id).limit(MAX_CORRECTION_JOBS_PER_REPORT + 1)
            ).mappings()
        )
        if len(values) > MAX_CORRECTION_JOBS_PER_REPORT:
            raise DomainError(
                "REPORT_CORRECTION_TOO_LARGE", "Split the reporting correction inventory", 503
            )
        return tuple(value for value in values if value is not None)

    @staticmethod
    def progress(value: ReportCorrectionWork) -> dict[str, object]:
        return {
            "state": value.state,
            "stage": value.stage,
            "created_at": value.created_at,
            "updated_at": value.updated_at,
            "available_at": value.available_at,
            "lease_token": str(value.lease_token) if value.lease_token else None,
            "lease_expires_at": value.lease_expires_at,
            "attempts": value.attempts,
            "consecutive_failures": value.consecutive_failures,
            "steps": value.steps,
            "reason": value.reason,
            "verified_fingerprint": value.verified_fingerprint,
            "candidate_fingerprint": value.candidate_fingerprint,
            "canonical_progress": canonical(value.progress),
        }

    def insert(self, value: ReportCorrectionWork) -> None:
        self.db.execute(
            insert(ReportCorrectionWorkRow).values(
                **self.request_metadata(value.request),
                day=value.request.day,
                canonical_request=schedule_canonical(value.request),
                **self.progress(value),
            )
        )

    def next_due(self, namespace: str, plan_ids: tuple[UUID, ...]) -> datetime | None:
        row = ReportCorrectionWorkRow
        value = self.db.scalar(
            select(func.min(row.available_at)).where(
                row.namespace == namespace,
                row.plan_id.in_(tuple(str(id) for id in plan_ids)),
                row.state.in_(("pending", "running")),
            )
        )
        return utc(value) if value is not None else None

    def due(
        self, namespace: str, plan_ids: tuple[UUID, ...], now: datetime
    ) -> ReportCorrectionWork | None:
        row = ReportCorrectionWorkRow
        query = (
            select(*row.__table__.c)
            .where(
                row.namespace == namespace,
                row.plan_id.in_(tuple(str(id) for id in plan_ids)),
                row.state.in_(("pending", "running")),
                row.available_at <= now,
                row.updated_at <= now,
            )
            .order_by(row.available_at, row.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        return self.decode(self.db.execute(query).mappings().one_or_none())

    def replace(
        self,
        expected: ReportCorrectionWork,
        value: ReportCorrectionWork,
        *,
        now: datetime,
        reclaim: bool = False,
    ) -> bool:
        if value.request != expected.request or value.created_at != expected.created_at:
            raise ValueError("Correction progress cannot change its immutable request")
        row = ReportCorrectionWorkRow
        query = update(row).where(
            row.id == str(expected.request.id),
            row.state == expected.state,
            row.updated_at == expected.updated_at,
            row.attempts == expected.attempts,
            row.lease_token == (str(expected.lease_token) if expected.lease_token else None),
        )
        if expected.state == "running":
            query = query.where(
                row.lease_expires_at <= now if reclaim else row.lease_expires_at > now
            )
        return self.db.scalar(query.values(**self.progress(value)).returning(row.id)) is not None
