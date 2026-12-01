"""Bounded current activity facts; no process identities or reservation authority."""

from typing import Literal

from pydantic import AwareDatetime, Field

from aris.core.access.schemas import AccessContract, Identifier


class NodeActivityQuery(AccessContract):
    node_id: Identifier


class ActivityGpu(AccessContract):
    gpu_uuid: Identifier
    index: int = Field(ge=0, strict=True)
    model: str = Field(min_length=1, max_length=256)
    state: Literal["idle", "busy", "unknown"]


class NodeActivityFact(AccessContract):
    node_id: Identifier
    agent_id: Identifier | None = None
    generated_at: AwareDatetime
    observed_at: AwareDatetime | None
    sample_seq: int = Field(ge=0, strict=True)
    current: bool
    stale_after_seconds: int = Field(ge=1, strict=True)
    gpus: tuple[ActivityGpu, ...] = Field(default=(), max_length=64)
