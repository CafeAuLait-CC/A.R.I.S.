"""Finalize an unchanged closed journal without replaying its original sample packets."""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from aris.core.access.history_schemas import (
    HistoricalMappingCapture,
    HistoricalMappingStabilityQuery,
)
from aris.core.commands.budgets import owned_transaction_budget, transaction_budget
from aris.core.contracts import DomainError
from aris.core.db import commit_owned_transaction
from aris.modules.lyra.build_lifecycle_repo import BuildLifecycleRepository
from aris.modules.lyra.captured_ledger_repo import CapturedLedgerRepository
from aris.modules.lyra.captured_ledger_schemas import CapturedLedgerWindow
from aris.modules.lyra.captured_ledger_service import check_captured_ledger
from aris.modules.lyra.consolidated_day_schemas import (
    ConsolidatedDayEvidence,
    ConsolidatedFragmentReference,
)
from aris.modules.lyra.coverage_build_repo import CoverageBuildRepository
from aris.modules.lyra.coverage_build_schemas import (
    AdmitCoverageWindow,
    completed_coverage_window_id,
)
from aris.modules.lyra.coverage_fragment import StoredCoverageFragment
from aris.modules.lyra.coverage_fragment_repo import CoverageFragmentRepository
from aris.modules.lyra.coverage_fragment_service import CoverageFragmentService
from aris.modules.lyra.coverage_schemas import ProcessingCoverageRequest
from aris.modules.lyra.coverage_stream_calendar import coverage_day_id, coverage_day_query
from aris.modules.lyra.coverage_stream_repo import CoverageStreamRepository
from aris.modules.lyra.coverage_stream_schemas import CoverageStreamState, StreamFragmentReference
from aris.modules.lyra.current_period_repo import CurrentPeriodCoverageRepository
from aris.modules.lyra.day_provenance import DaySnapshotProvenance
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.ledger_segment_schemas import ledger_read_configuration
from aris.modules.lyra.ledger_window_read import LedgerWindowQuery, LedgerWindowRead
from aris.modules.lyra.ledger_window_service import LedgerWindowReader
from aris.modules.lyra.source_prefix_repo import SourcePrefixRepository
from aris.modules.lyra.trace_consumer_schemas import (
    UsageTraceConsumeContext,
    canonical_trace,
    trace_fingerprint,
)
from aris.modules.lyra.usage_intervals import IntervalContract
from aris.modules.lyra.window_provenance import WindowSnapshotProvenance
from aris.modules.lyra.window_schemas import (
    MICROSECOND,
    SampledUsageWindow,
    WindowCoverageCell,
    usage_window_fingerprint,
)
from aris.modules.lyra.window_snapshot_repo import UsageWindowRepository
from aris.modules.lyra.window_snapshot_schemas import (
    CaptureUsageWindow,
    StoredUsageWindow,
    UsageWindowReceipt,
    window_snapshot_fingerprint,
)
from aris.modules.lyra.window_snapshot_service import UsageWindowSnapshotService
from aris.modules.vega.usage_archive_schemas import (
    UsageArchiveFreeze,
    UsageArchiveHead,
    UsageArchiveHeadQuery,
    UsageArchiveQuery,
)
from aris.modules.vega.usage_archive_service import VegaUsageArchive

if TYPE_CHECKING:
    from aris.modules.lyra.weekly_from_daily import DailyWindowReference


class _Cells(IntervalContract):
    cells: tuple[WindowCoverageCell, ...]


@dataclass(frozen=True)
class ConsolidatedDayAttempt:
    state: Literal["unavailable", "waiting_source", "refreshing", "saved"]
    receipt: UsageWindowReceipt | None = None
    refreshed: int = 0


@dataclass
class _RefreshWork:
    context: UsageTraceConsumeContext
    historical_revision: bool
    count: int = 0
    pending: bool = False


def joined_cells(fragments: tuple[StoredCoverageFragment, ...]) -> tuple[WindowCoverageCell, ...]:
    cells: list[WindowCoverageCell] = []
    for cell in sorted(
        (cell for row in fragments for cell in row.fragment.cells),
        key=lambda row: (row.gpu_uuid, row.start_at),
    ):
        if cells and (
            cells[-1].gpu_uuid,
            cells[-1].end_at,
            cells[-1].state,
            cells[-1].reason,
            cells[-1].owner_id,
            cells[-1].shared_owner_ids,
        ) == (
            cell.gpu_uuid,
            cell.start_at,
            cell.state,
            cell.reason,
            cell.owner_id,
            cell.shared_owner_ids,
        ):
            cells[-1] = cells[-1].model_copy(update={"end_at": cell.end_at})
        else:
            cells.append(cell)
    return tuple(cells)


def fragment_references(
    fragments: tuple[StoredCoverageFragment, ...],
) -> tuple[ConsolidatedFragmentReference, ...]:
    return tuple(
        ConsolidatedFragmentReference(
            **StreamFragmentReference.of(row).model_dump(),
            identity_revision=row.fragment.identity_revision,
            read_at=row.fragment.read_at,
        )
        for row in fragments
    )


def captured_windows(
    state: CoverageStreamState, fragments: tuple[StoredCoverageFragment, ...]
) -> tuple[CapturedLedgerWindow, ...]:
    return tuple(
        CapturedLedgerWindow(
            gpu_uuid=gpu,
            start_at=row.fragment.query.start_at,
            end_at=row.fragment.query.end_at,
            head=row.fragment.ledger,
        )
        for row in fragments
        for gpu in state.plan.configuration.gpu_uuids
    )


class ConsolidatedDayService:
    def saved_day(
        self, target: AdmitCoverageWindow
    ) -> StoredUsageWindow | DaySnapshotProvenance | WindowSnapshotProvenance | None:
        """Read an original saved result/header without capture, source locks or new work."""
        with self.sessions() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            transaction_budget(db, 100, 1000, 10000)
            value = UsageWindowRepository(db).retained(completed_coverage_window_id(target.id))
            if value is None:
                return None
            query = value.window.query if isinstance(value, StoredUsageWindow) else value.query
            config = (
                value.window.configuration
                if isinstance(value, StoredUsageWindow)
                else value.configuration
            )
            ref = (
                value.consolidation
                if isinstance(value, StoredUsageWindow)
                else value.consolidated_source
            )
            if (
                query != target.query
                or config.fingerprint != target.expected_configuration_fingerprint
                or ref is None
                or ref.build_plan_id != target.id
            ):
                raise DomainError(
                    "CONFLICT", "Saved consolidated day has different original input", 409
                )
            return value

    def __init__(self, windows: UsageWindowSnapshotService, *, refresh_limit: int = 4) -> None:
        if type(refresh_limit) is not int or not 1 <= refresh_limit <= 4:
            raise ValueError("Consolidation refresh limit requires one to four sources")
        self.windows, self.sessions = windows, windows.sessions
        self.refresh_limit = refresh_limit

    def _ledger(
        self,
        db: Session,
        state: CoverageStreamState,
        head: UsageLedgerHead,
        read_at: datetime,
        deadline: float,
    ) -> LedgerWindowRead:
        query = state.plan.request.query
        return LedgerWindowReader(
            self.sessions,
            ledger_read_configuration(query.node_id),
            clock=self.windows.clock,
            timeout_ms=min(self.windows.timeout_ms, 10000),
        ).read_in_transaction(
            db,
            LedgerWindowQuery(
                node_id=query.node_id, start_at=query.start_at, end_at=query.end_at, snapshot=head
            ),
            read_at=read_at,
            deadline=deadline,
        )

    def prepare_in_transaction(
        self,
        db: Session,
        target: AdmitCoverageWindow,
        *,
        deadline: float,
        work: _RefreshWork | None = None,
        revision_source: UsageArchiveHead | None = None,
    ) -> StoredUsageWindow | None:
        config = self.windows.configuration
        if (
            config is None
            or config.method != "indexed_sampled_residency_edges"
            or target.expected_configuration_fingerprint != config.fingerprint
        ):
            return None
        query = target.query
        day = query.start_at.astimezone(ZoneInfo(query.timezone)).date()
        if query != coverage_day_query(query.node_id, day, query.timezone):
            return None
        now = self.windows._now()
        padding = timedelta(seconds=max(60, config.trace.continuity.max_gap_seconds))
        if (
            query.owner_id is not None
            or query.end_at + padding > now
            or target.prefix_checkpoint is not None
        ):
            return None
        state = CoverageStreamRepository(db).get(coverage_day_id(config.fingerprint, query))
        from aris.modules.lyra.coverage_day_retirement_repo import (
            CoverageDayRetirementRepository,
            expired_coverage_day,
        )

        if (
            CoverageDayRetirementRepository(db).seal(coverage_day_id(config.fingerprint, query))
            is not None
        ):
            raise expired_coverage_day()
        if (
            state is None
            or state.plan.configuration != config
            or state.plan.request.query != query
            or state.position.covered_until != query.end_at
            or state.position.requires_rebuild
            or state.position.source is None
        ):
            return None
        fragments = CurrentPeriodCoverageRepository(db).fragments(state)
        if not fragments or any(
            row.fragment.identity_revision is None
            and any(cell.state == "recorded" for cell in row.fragment.cells)
            for row in fragments
        ):
            return None
        source = self.windows.archive.head_in_transaction(
            db, UsageArchiveHeadQuery(agent_id=config.trace.agent_id, node_id=query.node_id)
        )
        source_cursor = state.position.source
        if source_cursor.last_seq > source.highest_committed_seq:
            raise DomainError("CONFLICT", "Consolidated source exceeds the committed archive", 409)
        if revision_source is not None:
            if (
                revision_source.query != source.query
                or revision_source.highest_committed_seq > source.highest_committed_seq
            ):
                raise DomainError("CONFLICT", "Original day exceeds the current archive", 409)
            if (
                revision_source.highest_committed_seq < source_cursor.last_seq
                or revision_source.read_at < query.end_at + padding
            ):
                return None
            # Corrections must still see all late arrivals affecting the day or its edges.
            # Traffic for subsequent days need not be replayed into the original report.
            freeze = UsageArchiveFreeze(
                source=source.query,
                start_at=query.start_at - padding,
                end_at=query.end_at + padding,
                read_at=revision_source.read_at,
                through_seq=revision_source.highest_committed_seq,
            )
            archive = VegaUsageArchive(self.sessions, clock=self.windows.clock)
            (arrivals,) = archive.arrivals_outside_freezes_in_transaction(db, (freeze,))
            if arrivals:
                return None
            source = revision_source
        source_tails = []
        after = source_cursor.last_seq
        if source.highest_committed_seq - after > 4096:
            return None
        while after < source.highest_committed_seq:
            self.windows._deadline(deadline)
            tail = VegaUsageArchive(
                self.sessions, clock=self.windows.clock
            ).envelope_page_in_transaction(
                db,
                UsageArchiveQuery(
                    agent_id=config.trace.agent_id,
                    node_id=query.node_id,
                    after_seq=after,
                    through_seq=source.highest_committed_seq,
                ),
            )
            if tail.state == "gap":
                return None
            source_tails.append(tail)
            after = tail.next_after_seq
        now = self.windows._now()
        # Check only later arrivals' metadata in the day and its edge context.
        # The actual archive head remains explicit; an active current day need not stop.
        (late,) = VegaUsageArchive(
            self.sessions, clock=self.windows.clock
        ).arrivals_outside_freezes_in_transaction(
            db,
            (
                UsageArchiveFreeze(
                    source=source.query,
                    start_at=query.start_at - padding,
                    end_at=query.end_at,
                    read_at=now,
                    through_seq=source_cursor.last_seq,
                ),
            ),
        )
        if late:
            return None
        prefix = state.plan.request.prefix_checkpoint
        if prefix is not None:
            SourcePrefixRepository(db).checked(prefix, config.trace, query.start_at)
        original_fragments = fragments
        head = UsageLedgerRepository(db).head(query.node_id)
        changes = CapturedLedgerRepository(db).changed_windows(
            query.node_id, captured_windows(state, fragments), head.revision
        )
        changed = tuple(sorted({index // len(config.gpu_uuids) for index in changes}))
        prior_refreshes: dict[UUID, StoredCoverageFragment] = {}
        if changed and len(changed) <= 128:
            prior_refreshes = CoverageFragmentRepository(db).get_many(
                tuple(
                    uuid5(target.id, "refresh/" + str(fragments[index].request.id))
                    for index in changed
                )
            )
            if prior_refreshes:
                first = min(prior_refreshes.values(), key=lambda row: row.created_at)
                head = first.request.ledger
                if any(row.request.ledger != head for row in prior_refreshes.values()):
                    raise DomainError("CONFLICT", "Refreshed day ledger boundaries differ", 409)
                changes = CapturedLedgerRepository(db).changed_windows(
                    query.node_id, captured_windows(state, fragments), head.revision
                )
                changed = tuple(sorted({index // len(config.gpu_uuids) for index in changes}))
        refreshes: tuple[StoredCoverageFragment, ...] = ()
        if changed:
            if work is None or len(changed) > 128:
                return None
            selected = self._refresh(
                db, target.id, state, fragments, changed, head, work, deadline, prior_refreshes
            )
            if selected is None:
                return None
            refreshes = selected
            by_source = {row.fragment.source.id: row for row in refreshes}
            fragments = tuple(by_source.get(row.fragment.source.id, row) for row in fragments)
        references = fragment_references(fragments)
        identity = self.windows.identities.captures_stability_in_transaction(
            db,
            HistoricalMappingStabilityQuery(
                node_id=query.node_id,
                captures=tuple(
                    HistoricalMappingCapture(
                        end_at=row.end_at, through_revision=row.identity_revision
                    )
                    for row in references
                    if row.identity_revision is not None
                ),
            ),
        )
        check = check_captured_ledger(
            db, query, config, head, captured_windows(state, fragments), through=head
        )
        if not identity.unchanged or not check.sources_unchanged:
            return None
        now = self.windows._now()
        ledger = self._ledger(db, state, head, now, deadline)
        cells = joined_cells(fragments)
        draft = ConsolidatedDayEvidence.model_construct(
            build_plan_id=target.id,
            stream=state,
            fragments=fragment_references(original_fragments),
            refreshes=refreshes,
            source=source,
            source_tails=tuple(source_tails),
            ledger_check=check,
            identity_check=identity,
            ledger_selection_fingerprint=ledger.fingerprint,
            cells_fingerprint=trace_fingerprint(
                "consolidated_day_cells", canonical_trace(_Cells(cells=cells))
            ),
            read_at=now,
            fingerprint="0" * 64,
        )
        evidence = ConsolidatedDayEvidence.model_validate(
            {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
        )
        known = sum(row.microseconds for row in cells if row.state in ("recorded", "observed_idle"))
        unknown = sum(row.microseconds for row in cells if row.state == "unknown")
        uncovered = sum(row.microseconds for row in cells if row.state == "uncovered")
        verified = sum(row.microseconds for row in cells if row.state == "recorded")
        recorded = sum(
            (min(query.end_at, row.end_at) - max(query.start_at, row.start_at)) // MICROSECOND
            for row in ledger.active
        )
        complete = unknown == uncovered == 0
        window_draft = SampledUsageWindow.model_construct(
            query=query,
            configuration=config,
            source=source,
            ledger=head,
            identity_revision=identity.directory_revision,
            manifests=(),
            source_prefix_complete=True,
            coverage="complete" if complete else "partial" if known else "unknown",
            quota_usage_available=complete,
            recorded_microseconds=recorded,
            verified_usage_microseconds=verified,
            total_usage_microseconds=verified if complete else None,
            covered_gpu_microseconds=known,
            unknown_gpu_microseconds=unknown,
            uncovered_gpu_microseconds=uncovered,
            cells=cells,
            read_at=now,
            prefix_checkpoint=prefix,
            fingerprint="0" * 64,
        )
        window = SampledUsageWindow.model_validate(
            {
                **window_draft.model_dump(mode="json"),
                "fingerprint": usage_window_fingerprint(window_draft),
            }
        )
        request = CaptureUsageWindow(
            id=completed_coverage_window_id(target.id),
            query=query,
            expected_configuration_fingerprint=config.fingerprint,
            expected_source_fingerprint=source.fingerprint,
            ledger=head,
            manifests=(),
            prefix_checkpoint=prefix,
        )
        stored = StoredUsageWindow.model_construct(
            request=request,
            window=window,
            consolidation=evidence,
            event_id=uuid4(),
            created_at=self.windows._now(),
            fingerprint="0" * 64,
        )
        self.windows._deadline(deadline)
        return StoredUsageWindow.model_validate(
            {**stored.model_dump(mode="json"), "fingerprint": window_snapshot_fingerprint(stored)}
        )

    def _refresh(
        self,
        db: Session,
        plan_id: UUID,
        state: CoverageStreamState,
        fragments: tuple[StoredCoverageFragment, ...],
        changed: tuple[int, ...],
        head: UsageLedgerHead,
        work: _RefreshWork,
        deadline: float,
        existing: dict[UUID, StoredCoverageFragment],
    ) -> tuple[StoredCoverageFragment, ...] | None:
        ids = tuple(
            uuid5(plan_id, "refresh/" + str(fragments[index].request.id)) for index in changed
        )
        result = []
        for index, id in zip(changed, ids, strict=True):
            original = fragments[index]
            value = existing.get(id)
            if value is not None:
                if (
                    value.fragment.configuration != original.fragment.configuration
                    or value.fragment.source != original.fragment.source
                    or value.fragment.query != original.fragment.query
                ):
                    raise DomainError(
                        "CONFLICT", "Refreshed fragment has different fixed input", 409
                    )
                if CapturedLedgerRepository(db).changed(
                    state.plan.request.query.node_id,
                    state.plan.configuration.gpu_uuids,
                    captured_windows(state, (value,)),
                    head.revision,
                ):
                    return None  # A second change needs the original full correction path.
            elif work.count < self.refresh_limit and monotonic() < deadline - 2:
                value = (
                    CoverageFragmentService(self.windows.coverage)
                    .record_in_transaction(
                        db,
                        work.context,
                        ProcessingCoverageRequest(
                            **{**original.request.model_dump(), "id": id, "ledger": head}
                        ),
                        fixed_snapshot=True,
                    )
                    .stored
                )
                work.count += 1
                if work.historical_revision:
                    # Save this receipt before attempting another fragment or assembling
                    # the day. The next transaction reuses it under the same ledger head.
                    work.pending = True
                    return None
            else:
                work.pending = True
                continue
            result.append(value)
            self.windows._deadline(deadline)
        return None if work.pending else tuple(result)

    def capture(
        self,
        context: UsageTraceConsumeContext,
        target: AdmitCoverageWindow,
        *,
        revision_of: "DailyWindowReference | None" = None,
        wait_for_stream_until: datetime | None = None,
    ) -> ConsolidatedDayAttempt:
        if self.windows.configuration is None:
            raise DomainError("USAGE_NOT_CONFIGURED", "Consolidated capture is paused", 503)
        target = AdmitCoverageWindow.model_validate(target.model_dump(mode="json"))
        context = UsageTraceConsumeContext.model_validate(context.model_dump(mode="json"))
        if wait_for_stream_until is not None and wait_for_stream_until.utcoffset() is None:
            raise ValueError("Consolidation wait deadline requires a timezone")
        deadline = monotonic() + min(self.windows.timeout_ms / 1000, 30)
        try:
            with self.sessions() as db, ExitStack() as budget:
                self.windows._begin(db)
                budget.enter_context(
                    owned_transaction_budget(db, 100, 1000, min(self.windows.timeout_ms, 30000))
                )
                builds = CoverageBuildRepository(db)
                builds.lock(target.id)
                lifecycle = BuildLifecycleRepository(db)
                lifecycle.require_active(target.id, locked=wait_for_stream_until is None)
                repo = UsageWindowRepository(db)
                revision_source = None
                revision_after = None
                if revision_of is not None:
                    original = repo.get(revision_of.snapshot_id)
                    if (
                        original is None
                        or original.fingerprint != revision_of.snapshot_fingerprint
                        or original.request.query != target.query
                        or original.window.configuration.fingerprint
                        != target.expected_configuration_fingerprint
                    ):
                        raise DomainError("CONFLICT", "Original day reference differs", 409)
                    revision_source = original.window.source
                    # The published day may have a newer verified prefix than the
                    # stream that fed it. Earlier raw packets are outside this revision.
                    prefix = original.window.prefix_checkpoint
                    trace = original.window.configuration.trace
                    if prefix is not None:
                        SourcePrefixRepository(db).checked(prefix, trace, target.query.start_at)
                    revision_after = prefix.last_seq if prefix else trace.initial_after_seq
                prior = repo.get(completed_coverage_window_id(target.id))
                if prior is not None:
                    if (
                        prior.request.query != target.query
                        or prior.window.configuration.fingerprint
                        != target.expected_configuration_fingerprint
                    ):
                        raise DomainError(
                            "CONFLICT", "Saved consolidated day has different input", 409
                        )
                    if prior.consolidation is None or target.prefix_checkpoint is not None:
                        return ConsolidatedDayAttempt("unavailable")
                    if revision_source is not None and prior.window.source != revision_source:
                        raise DomainError("CONFLICT", "Saved revision source differs", 409)
                    return ConsolidatedDayAttempt(
                        "saved", UsageWindowReceipt(snapshot=prior, duplicate=True)
                    )
                if builds.get(target.id) is not None:
                    return ConsolidatedDayAttempt("unavailable")
                config = self.windows.configuration
                if config is None:
                    return ConsolidatedDayAttempt("unavailable")
                if (
                    wait_for_stream_until is not None
                    and config.method == "indexed_sampled_residency_edges"
                    and target.expected_configuration_fingerprint == config.fingerprint
                    and target.prefix_checkpoint is None
                    and target.query.owner_id is None
                    and target.query.end_at <= self.windows._now() < wait_for_stream_until
                ):
                    stream = CoverageStreamRepository(db).get(
                        coverage_day_id(config.fingerprint, target.query)
                    )
                    if (
                        stream is not None
                        and stream.plan.configuration == config
                        and stream.plan.request.query == target.query
                        and target.query
                        == coverage_day_query(
                            target.query.node_id,
                            target.query.start_at.astimezone(
                                ZoneInfo(target.query.timezone)
                            ).date(),
                            target.query.timezone,
                        )
                        and not stream.position.requires_rebuild
                        and stream.position.covered_until < target.query.end_at
                    ):
                        return ConsolidatedDayAttempt("waiting_source")
                if wait_for_stream_until is not None:
                    # A read-only wait leaves no lifecycle marker. Any path
                    # that can persist facts still fences concurrent stopping.
                    lifecycle.require_active(target.id, locked=True)
                VegaUsageArchive(
                    self.sessions, clock=self.windows.clock
                ).protect_source_in_transaction(
                    db,
                    UsageArchiveHeadQuery(
                        agent_id=config.trace.agent_id, node_id=config.trace.node_id
                    ),
                    after_seq=revision_after,
                )
                work = _RefreshWork(context, historical_revision=revision_of is not None)
                stored = self.prepare_in_transaction(
                    db, target, deadline=deadline, work=work, revision_source=revision_source
                )
                if stored is None:
                    if revision_of is not None and work.pending and not work.count:
                        raise DomainError(
                            "RETRYABLE_DATABASE_ERROR",
                            "No revision fragment fit the capture budget",
                            503,
                        )
                    if work.count:
                        self.windows._deadline(deadline)
                        commit_owned_transaction(db)
                    return ConsolidatedDayAttempt(
                        "refreshing" if work.pending else "unavailable", refreshed=work.count
                    )
                self.windows._append(repo, context, stored)
                db.flush()
                self.windows._deadline(deadline)
                commit_owned_transaction(db)
                return ConsolidatedDayAttempt(
                    "saved", UsageWindowReceipt(snapshot=stored, duplicate=False), work.count
                )
        except DBAPIError as error:
            raise self.windows._failure(error) from None

    def reverify_in_transaction(
        self, db: Session, saved: StoredUsageWindow, *, deadline: float
    ) -> None:
        evidence = saved.consolidation
        if evidence is None:
            raise ValueError("Consolidated verification requires an explicit source")
        state = CoverageStreamRepository(db).get(evidence.stream.plan.request.id)
        if state != evidence.stream:
            raise DomainError("CONFLICT", "Consolidated source journal changed", 409)
        # The immutable capture retains the original contiguous tail metadata.
        # This verifies saved consolidated facts; it is not another raw replay
        # and must remain usable after the separately authorized packet retirement.
        prefix = state.plan.request.prefix_checkpoint
        if prefix is not None:
            SourcePrefixRepository(db).checked(
                prefix, state.plan.configuration.trace, state.plan.request.query.start_at
            )
        fragments = CurrentPeriodCoverageRepository(db).fragments(state)
        if fragment_references(fragments) != evidence.fragments:
            raise DomainError("CONFLICT", "Consolidated fragments changed", 409)
        stored_refreshes = CoverageFragmentRepository(db).get_many(
            tuple(row.request.id for row in evidence.refreshes)
        )
        if any(stored_refreshes.get(row.request.id) != row for row in evidence.refreshes):
            raise DomainError("CONFLICT", "Consolidated refresh receipts changed", 409)
        by_source = {row.fragment.source.id: row for row in evidence.refreshes}
        fragments = tuple(by_source.get(row.fragment.source.id, row) for row in fragments)
        if joined_cells(fragments) != saved.window.cells:
            raise DomainError("CONFLICT", "Consolidated interval assembly changed", 409)
        identity_query = evidence.identity_check.query.model_copy(
            update={"through_revision": evidence.identity_check.directory_revision}
        )
        identity = self.windows.identities.captures_stability_in_transaction(db, identity_query)
        if not identity.unchanged or CapturedLedgerRepository(db).changed(
            saved.window.query.node_id,
            state.plan.configuration.gpu_uuids,
            captured_windows(state, fragments),
            saved.window.ledger.revision,
        ):
            raise DomainError(
                "CONFLICT", "Consolidated captures differ from their frozen boundaries", 409
            )
        ledger = self._ledger(db, state, saved.window.ledger, saved.window.read_at, deadline)
        if ledger.fingerprint != evidence.ledger_selection_fingerprint:
            raise DomainError("CONFLICT", "Consolidated ledger selection changed", 409)
        self.windows._deadline(deadline)
