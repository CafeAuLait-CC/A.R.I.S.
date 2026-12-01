"""Reconstruct immutable stable receipts independently of active recording handlers."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from aris.core.contracts import DomainError
from aris.modules.lyra.acceptance_retirement_repo import AcceptanceRetirementRepository
from aris.modules.lyra.derivation_repo import UsageDerivationRepository
from aris.modules.lyra.derivation_retirement_repo import DerivationRetirementRepository
from aris.modules.lyra.derivation_retirement_schemas import DerivationRetirement
from aris.modules.lyra.derivation_schemas import (
    StoredUsageDerivation,
    UsageDerivationRequest,
    canonical_derivation,
    derivation_fingerprint,
)
from aris.modules.lyra.ledger_repo import UsageLedgerRepository
from aris.modules.lyra.ledger_schemas import StoredUsageOperation, UsagePostingRequest
from aris.modules.lyra.models import (
    StableRecordingLinkRow,
    StableWindowAcceptanceRow,
    UsageLedgerOperationRow,
)
from aris.modules.lyra.recording_order_repo import RecordingReceiptOrderRepository
from aris.modules.lyra.stable_window_acceptance_repo import StableWindowAcceptanceRepository
from aris.modules.lyra.stable_window_acceptance_schemas import StoredAcceptedStableWindow
from aris.modules.lyra.stable_window_recording_schemas import (
    RecordAcceptedStableWindow,
    StableWindowRecordingEvidence,
    StableWindowRecordingReceipt,
)


class StableWindowRecordingRepository:
    @staticmethod
    def link(session: Session, receipt: StableWindowRecordingReceipt) -> None:
        session.add(
            StableRecordingLinkRow(
                operation_id=str(receipt.id),
                window_key=receipt.request.key,
                entry_id=str(receipt.ledger.entries[0]),
            )
        )
        session.flush()
        RecordingReceiptOrderRepository(session).append(
            "stable",
            receipt.id,
            receipt.ledger.head.node_id,
        )

    def evidence_for_operation(
        self, session: Session, operation_id: UUID
    ) -> StableWindowRecordingEvidence | None:
        row = (
            session.execute(
                select(*StableRecordingLinkRow.__table__.c).where(
                    StableRecordingLinkRow.operation_id == str(operation_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        accepted = StableWindowAcceptanceRepository(session).get(row["window_key"])
        if accepted is None:
            raise DomainError(
                "DEPENDENCY_UNAVAILABLE", "Stable link first acceptance is unavailable", 503
            )
        request = RecordAcceptedStableWindow(
            key=accepted.proof.window.key, expected_acceptance_fingerprint=accepted.fingerprint
        )
        receipt = self.get(session, request)
        if (
            receipt is None
            or request.operation_id != operation_id
            or str(receipt.ledger.entries[0]) != row["entry_id"]
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Stable recording link differs", 503)
        return StableWindowRecordingEvidence(
            acceptance=accepted, recording=receipt.model_copy(update={"duplicate": False})
        )

    def for_entry(
        self,
        session: Session,
        *,
        node_id: str,
        run_id: str,
        entry_id: UUID,
        trace_fingerprint: str,
        recording_fingerprint: str,
        read_at: datetime,
        through_recording_revision: int | None = None,
    ) -> StableWindowRecordingEvidence | None:
        query = (
            select(StableRecordingLinkRow.operation_id)
            .join(
                StableWindowAcceptanceRow,
                StableWindowAcceptanceRow.key == StableRecordingLinkRow.window_key,
            )
            .join(
                UsageLedgerOperationRow,
                UsageLedgerOperationRow.id == StableRecordingLinkRow.operation_id,
            )
            .where(
                StableRecordingLinkRow.entry_id == str(entry_id),
                StableWindowAcceptanceRow.node_id == node_id,
                StableWindowAcceptanceRow.run_id == run_id,
                StableWindowAcceptanceRow.configuration_fingerprint == recording_fingerprint,
                StableWindowAcceptanceRow.canonical_record.contains(
                    '"expected_trace_configuration_fingerprint":"' + trace_fingerprint + '"',
                    autoescape=True,
                ),
                UsageLedgerOperationRow.created_at <= read_at,
            )
            .order_by(UsageLedgerOperationRow.created_at, StableRecordingLinkRow.operation_id)
            .limit(1)
        )
        if through_recording_revision is not None:
            query = query.where(
                RecordingReceiptOrderRepository.membership(
                    "stable",
                    StableRecordingLinkRow.operation_id,
                    node_id,
                    through_recording_revision,
                )
            )
        operation_id = session.scalar(query)
        return self.evidence_for_operation(session, UUID(operation_id)) if operation_id else None

    def for_entries(
        self,
        session: Session,
        *,
        node_id: str,
        pairs: tuple[tuple[str, UUID], ...],
        trace_fingerprint: str,
        recording_fingerprint: str,
        read_at: datetime,
        through_recording_revision: int | None = None,
    ) -> dict[tuple[str, UUID], StableWindowRecordingEvidence]:
        if len(pairs) > 128 or len(set(pairs)) != len(pairs):
            raise ValueError("stable evidence requires at most 128 unique run/entry pairs")
        if not pairs:
            return {}
        link, accepted, operation = (
            StableRecordingLinkRow,
            StableWindowAcceptanceRow,
            UsageLedgerOperationRow,
        )
        query = (
            select(
                accepted.run_id,
                link.entry_id,
                link.operation_id,
                func.row_number()
                .over(
                    partition_by=(accepted.run_id, link.entry_id),
                    order_by=(operation.created_at, link.operation_id),
                )
                .label("candidate_rank"),
            )
            .join(accepted, accepted.key == link.window_key)
            .join(operation, operation.id == link.operation_id)
            .where(
                or_(
                    *(
                        and_(accepted.run_id == run, link.entry_id == str(entry))
                        for run, entry in pairs
                    )
                ),
                accepted.node_id == node_id,
                accepted.configuration_fingerprint == recording_fingerprint,
                accepted.canonical_record.contains(
                    '"expected_trace_configuration_fingerprint":"' + trace_fingerprint + '"',
                    autoescape=True,
                ),
                operation.created_at <= read_at,
            )
            .order_by(operation.created_at, link.operation_id)
        )
        if through_recording_revision is not None:
            query = query.where(
                RecordingReceiptOrderRepository.membership(
                    "stable", link.operation_id, node_id, through_recording_revision
                )
            )
        selected: dict[tuple[str, UUID], UUID] = {}
        ranked = query.subquery()
        for run, entry, id in session.execute(
            select(ranked.c.run_id, ranked.c.entry_id, ranked.c.operation_id).where(
                ranked.c.candidate_rank == 1
            )
        ):
            selected[(run, UUID(entry))] = UUID(id)
        evidence = self.evidence_for_operations(session, tuple(dict.fromkeys(selected.values())))
        return {pair: evidence[id] for pair, id in selected.items() if id in evidence}

    def evidence_for_operations(
        self, session: Session, operation_ids: tuple[UUID, ...]
    ) -> dict[UUID, StableWindowRecordingEvidence]:
        if len(operation_ids) > 128 or len(set(operation_ids)) != len(operation_ids):
            raise ValueError("stable evidence requires at most 128 unique operation IDs")
        if not operation_ids:
            return {}
        links = (
            session.execute(
                select(*StableRecordingLinkRow.__table__.c).where(
                    StableRecordingLinkRow.operation_id.in_(tuple(str(id) for id in operation_ids))
                )
            )
            .mappings()
            .all()
        )
        acceptances = StableWindowAcceptanceRepository(session).get_many(
            tuple(dict.fromkeys(row["window_key"] for row in links))
        )
        operations = UsageLedgerRepository(session).operations(
            tuple(UUID(row["operation_id"]) for row in links)
        )
        requests = {
            UUID(row["operation_id"]): RecordAcceptedStableWindow(
                key=row["window_key"],
                expected_acceptance_fingerprint=acceptances[row["window_key"]].fingerprint,
            )
            for row in links
            if row["window_key"] in acceptances
        }
        ids = tuple(request.derivation_id for request in requests.values())
        retired: dict[UUID, DerivationRetirement] = {}
        try:
            derivations = UsageDerivationRepository(session).get_many(ids)
        except DomainError as error:
            if error.code != "USAGE_DETAIL_EXPIRED":
                raise
            retired = DerivationRetirementRepository(session).get_many(ids)
            derivations = UsageDerivationRepository(session).get_many(
                tuple(id for id in ids if id not in retired)
            )
        result = {}
        for row in links:
            id = UUID(row["operation_id"])
            accepted = acceptances.get(row["window_key"])
            request = requests.get(id)
            operation = operations.get(id)
            if (
                accepted is None
                or request is None
                or operation is None
                or request.operation_id != id
            ):
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Stable recording dependencies differ", 503
                )
            if request.derivation_id in retired:
                receipt = self._retained_receipt(
                    retired[request.derivation_id], accepted, request, operation, duplicate=False
                )
            else:
                expected = self._posting(accepted, request, derivations.get(request.derivation_id))
                receipt = self._receipt(accepted, request, operation, expected, duplicate=False)
            if str(receipt.ledger.entries[0]) != row["entry_id"]:
                raise DomainError("DEPENDENCY_UNAVAILABLE", "Stable recording link differs", 503)
            result[id] = StableWindowRecordingEvidence(acceptance=accepted, recording=receipt)
        return result

    @staticmethod
    def derivation_request(
        accepted: StoredAcceptedStableWindow, request: RecordAcceptedStableWindow
    ) -> UsageDerivationRequest:
        original = accepted.proof.original
        return UsageDerivationRequest(
            id=request.derivation_id,
            sources=original.sources,
            as_of=accepted.request.window.reference.source_cutoff,
            identity_revision=accepted.request.identity_revision,
            continuity=original.continuity,
            formation=original.formation,
        )

    def posting(
        self,
        session: Session,
        accepted: StoredAcceptedStableWindow,
        request: RecordAcceptedStableWindow,
    ) -> UsagePostingRequest:
        return self._posting(
            accepted, request, UsageDerivationRepository(session).get(request.derivation_id)
        )

    @staticmethod
    def _posting(
        accepted: StoredAcceptedStableWindow,
        request: RecordAcceptedStableWindow,
        stored: StoredUsageDerivation | None,
    ) -> UsagePostingRequest:
        if stored is None:
            raise DomainError("NOT_FOUND", "Stable derivation not found", 404)
        artifact = stored.artifact
        attributed = artifact.analysis.request.attribution
        matches = [
            index
            for index, candidate in enumerate(attributed.residency.sessions)
            if candidate == accepted.proof.original.candidate
        ]
        if (
            artifact.request
            != StableWindowRecordingRepository.derivation_request(accepted, request)
            or len(matches) != 1
        ):
            raise DomainError("CONFLICT", "Stable derivation differs from first evidence", 409)
        index = matches[0]
        identity = attributed.attributions[index].identity
        if identity.status != "resolved" or identity.user_id != accepted.parent_identity.user_id:
            raise DomainError("USAGE_NEEDS_REVIEW", "Stable owner differs from entire parent", 409)
        return UsagePostingRequest(
            id=request.operation_id,
            derivation_id=request.derivation_id,
            session_index=index,
            expected_result_fingerprint=stored.receipt.result_fingerprint,
            expected_configuration_fingerprint=accepted.configuration.fingerprint,
        )

    def receipt(
        self,
        session: Session,
        accepted: StoredAcceptedStableWindow,
        request: RecordAcceptedStableWindow,
        operation: StoredUsageOperation,
        *,
        duplicate: bool,
    ) -> StableWindowRecordingReceipt:
        try:
            expected = self.posting(session, accepted, request)
        except DomainError as error:
            if error.code != "USAGE_DETAIL_EXPIRED":
                raise
            retired = DerivationRetirementRepository(session).get(request.derivation_id)
            if retired is None:
                raise DomainError(
                    "DEPENDENCY_UNAVAILABLE", "Retired success is missing", 503
                ) from None
            return self._retained_receipt(
                retired, accepted, request, operation, duplicate=duplicate
            )
        return self._receipt(
            accepted,
            request,
            operation,
            expected,
            duplicate=duplicate,
        )

    @staticmethod
    def _retained_receipt(
        retired: DerivationRetirement,
        accepted: StoredAcceptedStableWindow,
        request: RecordAcceptedStableWindow,
        operation: StoredUsageOperation,
        *,
        duplicate: bool,
    ) -> StableWindowRecordingReceipt:
        saved = retired.recording
        raw_request = StableWindowRecordingRepository.derivation_request(accepted, request)
        if (
            saved.request != request
            or saved.acceptance != accepted.receipt(duplicate=False)
            or saved.ledger != operation.receipt.model_copy(update={"duplicate": False})
            or retired.provenance.receipt.request_fingerprint
            != derivation_fingerprint(canonical_derivation(raw_request), result=False)
            or operation.request
            != UsagePostingRequest(
                id=request.operation_id,
                derivation_id=request.derivation_id,
                session_index=saved.session_index,
                expected_result_fingerprint=saved.derivation_result_fingerprint,
                expected_configuration_fingerprint=accepted.configuration.fingerprint,
            )
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Retired stable success differs", 503)
        return saved.model_copy(update={"duplicate": duplicate})

    @staticmethod
    def _receipt(
        accepted: StoredAcceptedStableWindow,
        request: RecordAcceptedStableWindow,
        operation: StoredUsageOperation,
        expected: UsagePostingRequest,
        *,
        duplicate: bool,
    ) -> StableWindowRecordingReceipt:
        if operation.request != expected or operation.receipt.head.node_id != (
            accepted.proof.original.parent_run.first.node_id
        ):
            raise DomainError("CONFLICT", "Stable ledger operation has different evidence", 409)
        return StableWindowRecordingReceipt(
            request=request,
            acceptance=accepted.receipt(duplicate=False),
            derivation_result_fingerprint=expected.expected_result_fingerprint,
            session_index=expected.session_index,
            ledger=operation.receipt.model_copy(update={"duplicate": False}),
            duplicate=duplicate,
        )

    def get(
        self, session: Session, request: RecordAcceptedStableWindow
    ) -> StableWindowRecordingReceipt | None:
        try:
            accepted = StableWindowAcceptanceRepository(session).get(request.key)
        except DomainError as error:
            if error.code != "USAGE_DETAIL_EXPIRED":
                raise
            return self.retained(session, request)
        if accepted is None:
            raise DomainError("NOT_FOUND", "Accepted stable window not found", 404)
        if accepted.fingerprint != request.expected_acceptance_fingerprint:
            raise DomainError("CONFLICT", "First accepted stable window differs", 409)
        operation = UsageLedgerRepository(session).operation(request.operation_id)
        return (
            self.receipt(session, accepted, request, operation, duplicate=True)
            if operation
            else None
        )

    @staticmethod
    def retained(
        session: Session, request: RecordAcceptedStableWindow
    ) -> StableWindowRecordingReceipt:
        pair = AcceptanceRetirementRepository(session).get(request.key)
        if pair is None:
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Retired acceptance is missing", 503)
        saved = pair[1].recording
        if saved.request != request:
            raise DomainError("CONFLICT", "First accepted stable window differs", 409)
        operation = UsageLedgerRepository(session).operation(request.operation_id)
        link = session.execute(
            select(StableRecordingLinkRow.window_key, StableRecordingLinkRow.entry_id).where(
                StableRecordingLinkRow.operation_id == str(request.operation_id)
            )
        ).one_or_none()
        if (
            operation is None
            or operation.receipt.model_copy(update={"duplicate": False}) != saved.ledger
            or operation.request
            != UsagePostingRequest(
                id=request.operation_id,
                derivation_id=request.derivation_id,
                session_index=saved.session_index,
                expected_result_fingerprint=saved.derivation_result_fingerprint,
                expected_configuration_fingerprint=(
                    saved.acceptance.first_request.expected_recording_configuration_fingerprint
                ),
            )
            or link is None
            or tuple(link) != (request.key, str(saved.ledger.entries[0]))
        ):
            raise DomainError("DEPENDENCY_UNAVAILABLE", "Retired stable success differs", 503)
        return saved.model_copy(update={"duplicate": True})
