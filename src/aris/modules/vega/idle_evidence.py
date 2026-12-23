"""Read-only proof of an unbroken, fresh per-device idle interval."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy.orm import Session

from aris.core.time import utc
from aris.modules.vega.gpu_activity import gpu_activity
from aris.modules.vega.idle_evidence_repo import IdleEvidenceRepository, IdleHead
from aris.modules.vega.resource_schemas import ResourceObservation
from aris.modules.vega.schemas import Heartbeat
from aris.modules.vega.usage_service import _original_report


@dataclass(frozen=True)
class IdleEvidence:
    node_id: str
    gpu_uuid: str
    agent_id: str
    first_seq: int
    last_seq: int
    idle_since: datetime
    observed_at: datetime
    fingerprint: str


@dataclass(frozen=True)
class _Frame:
    seq: int
    gpu: datetime
    compute: datetime
    received: datetime


def _idle(resource: ResourceObservation, gpu_uuid: str) -> bool:
    gpu, compute = resource.gpu, resource.compute
    if gpu.quality != "ok" or compute.quality != "ok" or compute.reported_processes is None:
        return False
    devices = {item.gpu_uuid: item for item in gpu.gpus}
    counts = {item.gpu_uuid: item for item in compute.gpus}
    if (
        gpu_uuid not in devices
        or devices.keys() != counts.keys()
        or compute.reported_processes > sum(part.reported_processes for part in compute.gpus)
    ):
        return False
    target, processes = devices[gpu_uuid], counts[gpu_uuid]
    return (
        processes.reported_memory_mib in (0, None)
        and gpu_activity(
            target.memory_used_mib, target.utilization_percent, processes.reported_processes
        )
        == "idle"
    )


class VegaIdleEvidence:
    def __init__(self, stale_after_seconds: int):
        if stale_after_seconds <= 0:
            raise ValueError("A positive freshness limit is required")
        self.freshness = timedelta(seconds=stale_after_seconds)

    def read_in_transaction(
        self,
        db: Session,
        *,
        node_id: str,
        gpu_uuid: str,
        since: datetime,
        now: datetime,
        lock: bool = False,
    ) -> IdleEvidence | None:
        if now.utcoffset() is None or since.utcoffset() is None:
            raise ValueError("Idle evidence requires explicit time zones")
        now = utc(now)
        since = max(utc(since), now - timedelta(minutes=245))
        if since >= now:
            return None
        repo = IdleEvidenceRepository(db)
        try:
            with db.no_autoflush:
                head = repo.head(node_id, gpu_uuid, lock=lock)
                if head is None or any(
                    not now - self.freshness < utc(stamp) <= now
                    for stamp in (
                        head.observed_at,
                        head.received_at,
                        head.telemetry_at,
                        head.telemetry_received_at,
                    )
                ):
                    return None
                return self._read(repo, head, node_id, gpu_uuid, since, now)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            # Invalid stored facts are never evidence of absence.
            return None

    def _read(
        self,
        repo: IdleEvidenceRepository,
        head: IdleHead,
        node_id: str,
        gpu_uuid: str,
        since: datetime,
        now: datetime,
    ) -> IdleEvidence | None:
        current = ResourceObservation.model_validate(head.observation)
        projected = next((gpu for gpu in current.gpu.gpus if gpu.gpu_uuid == gpu_uuid), None)
        if projected is None or (projected.memory_used_mib, projected.utilization_percent) != (
            head.memory_used_mib,
            head.utilization_percent,
        ):
            return None
        last = first = None
        digest = sha256(gpu_uuid.encode())
        fingerprint = ""
        later = now
        for row in repo.suffix(head, since):
            report = _original_report(row, head.agent_id, node_id)
            observed, received = report.observed_at, utc(row.received_at)
            if (
                report.sent_at > now
                or observed > later
                or received > now
                or abs(received - observed) >= self.freshness
            ):
                break
            if row.seq == head.last_seq and (
                observed != utc(head.observed_at) or received != utc(head.received_at)
            ):
                return None
            later = observed
            digest.update(row.fingerprint.encode("ascii"))
            digest.update(received.isoformat(timespec="microseconds").encode("ascii"))
            if isinstance(report, Heartbeat):
                # Heartbeats normally arrive just before the corresponding GPU
                # report. Neither advance a GPU clock nor compare mixed arrivals.
                if report.collector_status != "ok":
                    break
                continue
            resource = report.resources
            if not _idle(resource, gpu_uuid):
                break
            frame = _Frame(
                row.seq, resource.gpu.observed_at, resource.compute.observed_at, received
            )
            earliest = min(frame.gpu, frame.compute, received)
            if earliest < since or max(received, observed) - earliest >= self.freshness:
                break
            if first is None:
                if (
                    frame.seq != head.telemetry_seq
                    or frame.gpu != utc(head.telemetry_at)
                    or received != utc(head.telemetry_received_at)
                    or current.gpu != resource.gpu
                    or current.compute != resource.compute
                    or now - earliest >= self.freshness
                ):
                    return None
                last = frame
            elif not (
                timedelta(0) < first.gpu - frame.gpu < self.freshness
                and timedelta(0) <= first.compute - frame.compute < self.freshness
                and timedelta(0) < first.received - frame.received < self.freshness
            ):
                break
            first = frame
            fingerprint = digest.hexdigest()
        if not first or not last or first.seq == last.seq:
            return None
        # Require the entire interval on all three clocks. Cached process
        # summaries and bursts of replayed samples cannot add unobserved time.
        start = max(first.gpu, first.compute, first.received)
        end = min(last.gpu, last.compute, last.received)
        if start >= end:
            return None
        return IdleEvidence(
            node_id, gpu_uuid, head.agent_id, first.seq, last.seq, start, end, fingerprint
        )
