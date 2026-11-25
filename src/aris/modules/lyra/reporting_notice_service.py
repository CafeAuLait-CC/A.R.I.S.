"""Explicit reception notices over saved facts and the existing notification outbox."""

from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.commands.budgets import database_failure, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.core.notifications.schemas import NotificationHandle, NotificationIntent
from aris.core.notifications.service import NotificationService
from aris.modules.lyra.reporting_gap_history_repo import ReportingGapHistoryRepository
from aris.modules.lyra.reporting_gap_history_schemas import ReportingGapScanPosition
from aris.modules.lyra.reporting_gap_history_service import ReportingGapHistoryService
from aris.modules.lyra.reporting_notice_repo import ReportingNoticeRepository
from aris.modules.lyra.reporting_notice_schemas import ReportingNotice, reporting_notice_id
from aris.modules.lyra.reporting_notice_template import ReportingNoticeTemplate
from aris.modules.vega.usage_archive_schemas import UsageArchiveHeadQuery


class ReportingNoticeService:
    def __init__(
        self,
        history: ReportingGapHistoryService,
        notifications: NotificationService,
        *,
        operator_id: UUID,
        sources: tuple[UsageArchiveHeadQuery, ...],
        automatic_after: datetime,
    ) -> None:
        if (
            notifications.sessions is not history.sessions
            or notifications.recipient_user_ids is None
            or not notifications.recipient_user_ids
            or len(notifications.recipient_user_ids) > 8
            or not 1 <= len(sources) <= 8
            or len(set(sources)) != len(sources)
            or len({s.node_id for s in sources}) != len(sources)
            or automatic_after.tzinfo is None
            or set(notifications.templates) != {ReportingNoticeTemplate.definition.template_id}
        ):
            raise ValueError("Reception notices require one explicit bounded delivery scope")
        self.history, self.notifications = history, notifications
        self.sessions, self.operator_id = history.sessions, operator_id
        self.sources, self.automatic_after = sources, automatic_after
        notifications.delivery_guard = self.require_delivery_in_transaction

    def _operator(self, db: Session, source: UsageArchiveHeadQuery) -> None:
        if source not in self.sources:
            raise DomainError("PERMISSION_DENIED", "Reporting source is outside this scope", 403)
        for permission, scope in (
            ("identity.manage", AccessScope(type="global", id="*")),
            ("usage.read_all", AccessScope(type="node", id=source.node_id)),
        ):
            self.notifications.access.require_in_transaction(
                db, AccessRequest(user_id=self.operator_id, permission=permission, scope=scope)
            )

    def _recipient(self, db: Session, user_id: UUID, source: UsageArchiveHeadQuery) -> None:
        self.notifications.target(db, str(user_id))
        self.notifications.access.require_in_transaction(
            db,
            AccessRequest(
                user_id=user_id,
                permission="usage.read_general",
                scope=AccessScope(type="node", id=source.node_id),
            ),
        )

    def _open(self, db: Session, source: UsageArchiveHeadQuery) -> ReportingNotice | None:
        position = ReportingGapHistoryRepository(db).position(source)
        if position is None or position.open_received_gap is None:
            return None
        now = self.notifications.now()
        marker = position.open_received_gap
        head = self.history.preview.source.retention_state_in_transaction(
            db, source
        ).highest_committed_seq
        if (
            head != int(position.last_report.seq)
            or marker.detected_at < self.automatic_after
            or marker.detected_at > now
            or position.last_report.received_at > now
        ):
            return None
        return ReportingNotice(
            kind="silence",
            source=source,
            source_seq=int(position.last_report.seq),
            last_received_at=position.last_report.received_at,
            occurred_at=marker.detected_at,
            threshold_seconds=marker.threshold_seconds,
        )

    def _recoveries(
        self, db: Session, source: UsageArchiveHeadQuery
    ) -> tuple[ReportingNotice, ...]:
        now = self.notifications.now()
        requests = ReportingNoticeRepository(db)
        result = []
        for saved in ReportingGapHistoryRepository(db).latest(source, 16, None):
            gap = saved.gap
            if (
                saved.recorded_at < self.automatic_after
                or saved.recorded_at > now
                or not gap.large_received_interval
            ):
                continue
            first = requests.get(
                reporting_notice_id(source, "silence", int(gap.previous_report.seq)),
                self.operator_id,
            )
            if first is None:
                continue
            if (
                first.kind != "silence"
                or first.source != source
                or first.last_received_at != gap.previous_report.received_at
                or first.occurred_at > saved.recorded_at
                or first.threshold_seconds != saved.threshold_seconds
            ):
                raise DomainError("CONFLICT", "Reception recovery differs from its notice", 409)
            result.append(
                ReportingNotice(
                    kind="recovery",
                    source=source,
                    source_seq=int(gap.next_report.seq),
                    last_received_at=gap.next_report.received_at,
                    previous_seq=int(gap.previous_report.seq),
                    previous_received_at=gap.previous_report.received_at,
                    threshold_seconds=saved.threshold_seconds,
                    occurred_at=saved.recorded_at,
                )
            )
        return tuple(result)

    def _enqueue(self, db: Session, notice: ReportingNotice) -> tuple[NotificationHandle, ...]:
        self._operator(db, notice.source)
        if notice.occurred_at < self.automatic_after:
            return ()
        recipients = self.notifications.recipient_user_ids
        assert recipients is not None
        selected = []
        for user_id in sorted(recipients):
            try:
                self._recipient(db, user_id, notice.source)
            except DomainError as error:
                if error.code in {"PERMISSION_DENIED", "RECIPIENT_UNAVAILABLE"}:
                    continue
                raise
            if notice.kind == "recovery":
                try:
                    received = self.notifications.delivered_in_transaction(
                        db,
                        reporting_notice_id(notice.source, "silence", notice.previous_seq),
                        user_id,
                    )
                except DomainError as error:
                    if error.code == "RECIPIENT_CHANGED":
                        continue
                    raise
                if not received:
                    continue
            selected.append(user_id)
        if not selected:
            return ()
        ReportingNoticeRepository(db).ensure(notice, self.operator_id, self.notifications.now())
        result = tuple(
            self.notifications.enqueue(
                db,
                NotificationIntent(
                    event_id=notice.event_id,
                    recipient_user_id=user_id,
                    template_id=ReportingNoticeTemplate.definition.template_id,
                    parameters=notice.model_dump(mode="json"),
                    request_id="reporting-notice-" + str(notice.event_id),
                ),
            )
            for user_id in selected
        )
        self._operator(db, notice.source)
        return result

    def capture(self, source: UsageArchiveHeadQuery) -> tuple[NotificationHandle, ...]:
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 5000)
                self._operator(db, source)
                opened = self._open(db, source)
                material = (opened,) if opened is not None else self._recoveries(db, source)
                result = tuple(
                    handle for notice in material for handle in self._enqueue(db, notice)
                )
                commit_owned_transaction(db)
                return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Reception notice capture unavailable", 503
            ) from None

    def delivery_test(
        self, source: UsageArchiveHeadQuery, test_id: UUID
    ) -> tuple[NotificationHandle, ...]:
        """Explicit operator test; never changes reception history or a node fact."""
        try:
            with self.sessions() as db:
                transaction_budget(db, 100, 1000, 5000)
                self._operator(db, source)
                notice = ReportingNoticeRepository(db).get(
                    reporting_notice_id(source, "delivery_test", test_id), self.operator_id
                ) or ReportingNotice(
                    kind="delivery_test",
                    source=source,
                    test_id=test_id,
                    occurred_at=self.notifications.now(),
                )
                result = self._enqueue(db, notice)
                commit_owned_transaction(db)
                return result
        except DBAPIError as error:
            raise DomainError(
                database_failure(error), "Reception test capture unavailable", 503
            ) from None

    def require_delivery_in_transaction(
        self, db: Session, recipient_id: UUID, event_id: UUID
    ) -> None:
        notice = ReportingNoticeRepository(db).get(event_id, self.operator_id)
        if (
            notice is None
            or not self.automatic_after <= notice.occurred_at <= self.notifications.now()
        ):
            raise DomainError("NOTIFICATION_CHANGED", "Reception notice is unavailable", 409)
        self._operator(db, notice.source)
        self._recipient(db, recipient_id, notice.source)
        if notice.kind == "silence" and self._open(db, notice.source) != notice:
            raise DomainError(
                "RECEPTION_ALREADY_CHANGED", "The interruption is no longer current", 409
            )
        if notice.kind == "recovery":
            position: ReportingGapScanPosition | None = ReportingGapHistoryRepository(db).position(
                notice.source
            )
            if (
                notice not in self._recoveries(db, notice.source)
                or position is None
                or position.open_received_gap is not None
                or position.last_report.received_at > self.notifications.now()
                or int(position.last_report.seq) < (notice.source_seq or 0)
                or not self.notifications.delivered_in_transaction(
                    db,
                    reporting_notice_id(notice.source, "silence", notice.previous_seq),
                    recipient_id,
                )
            ):
                raise DomainError("RECEPTION_ALREADY_CHANGED", "Recovery evidence changed", 409)
