from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field

from aris.core.access.schemas import AccessContract, AccessScope, Identifier

PERMISSION = "reminder.manage_own"
GLOBAL = AccessScope(type="global", id="*")
WAKE_CHANNEL = "aris_gpu_watches"
STABLE_SECONDS = 30
MAX_WAIT_SECONDS = 86400
TEMPLATE = "gpu.watch.observed_idle"
EVENT_NAMESPACE = UUID("8e090d69-509e-4390-b2ea-630643189b3e")


def notice_event_id(identifier: UUID) -> UUID:
    return uuid5(EVENT_NAMESPACE, str(identifier))


class CreateGpuWatch(AccessContract):
    id: UUID
    node_id: Identifier
    expires_at: AwareDatetime


class CancelGpuWatch(AccessContract):
    id: UUID
    expected_version: int = Field(ge=1, strict=True)


class GpuWatchQuery(AccessContract):
    state: Literal["waiting", "history", "all"] = "all"
    limit: int = Field(default=20, ge=1, le=50, strict=True)
    before_id: UUID | None = None


class FiredGpu(AccessContract):
    index: int = Field(ge=0, strict=True)
    model: str = Field(min_length=1, max_length=256)
    observed_at: AwareDatetime


class GpuWatchView(AccessContract):
    id: UUID
    node_id: Identifier
    expires_at: AwareDatetime
    created_at: AwareDatetime
    updated_at: AwareDatetime
    version: int = Field(ge=1, strict=True)
    state: Literal["waiting", "notified", "cancelled", "expired", "stopped"]
    fired_gpu: FiredGpu | None = None
    delivery_state: Literal["queued", "running", "delivered", "failed", "uncertain"] | None = None


class GpuWatchPage(AccessContract):
    items: tuple[GpuWatchView, ...] = Field(max_length=50)
    next_before_id: UUID | None = None
    stable_seconds: Literal[30] = 30


class GpuWatchNotice(AccessContract):
    id: UUID
    node_id: Identifier
    index: int = Field(ge=0, strict=True)
    model: str = Field(min_length=1, max_length=256)
    observed_at: AwareDatetime


class WatchTick(AccessContract):
    waiting: int = Field(ge=0, le=64, strict=True)
    changed: int = Field(ge=0, le=64, strict=True)
    notified: int = Field(ge=0, le=64, strict=True)
    next_due_at: AwareDatetime | None
