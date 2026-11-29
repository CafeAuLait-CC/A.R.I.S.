import hashlib
import json
from typing import Literal

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from aris.core.contracts import Contract


class GpuTargetQuery(Contract):
    gpu_uuid: str = Field(min_length=1, max_length=128)


class NodeGpuInventoryQuery(Contract):
    node_id: str = Field(min_length=1, max_length=128)


class NodeGpuInventoryFact(Contract):
    """Complete present-device IDs in the caller's snapshot; no health or permission claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    node_id: str
    gpu_uuids: tuple[str, ...] = Field(max_length=128)
    generated_at: AwareDatetime

    @model_validator(mode="after")
    def unique_inventory(self) -> "NodeGpuInventoryFact":
        if self.gpu_uuids != tuple(sorted(set(self.gpu_uuids))):
            raise ValueError("Node inventory must contain each present GPU exactly once")
        return self

    @property
    def fingerprint(self) -> str:
        body = json.dumps(
            {"node_id": self.node_id, "gpu_uuids": self.gpu_uuids},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(b"aris.vega.node_gpu_inventory\x00" + body.encode()).hexdigest()


class GpuCatalogQuery(Contract):
    limit: int = Field(default=100, ge=1, le=100, strict=True)


class NodeGpuLabelQuery(Contract):
    """Last-known labels including absent devices; no claim of current availability."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    node_id: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=100, ge=1, le=100, strict=True)


class GpuInventoryLabel(Contract):
    model_config = ConfigDict(extra="forbid", frozen=True)
    gpu_uuid: str
    node_id: str
    index: int = Field(ge=0)
    model: str = Field(min_length=1, max_length=256)


class GpuCatalogPage(Contract):
    labels: tuple[GpuInventoryLabel, ...] = Field(max_length=100)
    truncated: bool

    @model_validator(mode="after")
    def unique_targets(self) -> "GpuCatalogPage":
        if len({label.gpu_uuid for label in self.labels}) != len(self.labels):
            raise ValueError("catalog labels must be unique")
        return self


class GpuLabelQuery(Contract):
    model_config = ConfigDict(extra="forbid", frozen=True)
    gpu_uuids: tuple[str, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def bounded_unique(self) -> "GpuLabelQuery":
        if len(set(self.gpu_uuids)) != len(self.gpu_uuids) or any(
            not 1 <= len(value) <= 128 for value in self.gpu_uuids
        ):
            raise ValueError("GPU labels require bounded unique targets")
        return self


class GpuTargetFact(Contract):
    """Durable target identity and freshness; no reservation decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at: AwareDatetime
    gpu_uuid: str
    node_id: str
    present: bool
    node_status: Literal["ONLINE", "STALE", "OFFLINE", "UNKNOWN"]
    telemetry_status: Literal["CURRENT", "STALE", "MISSING", "ERROR"]
    observed_at: AwareDatetime | None
    received_at: AwareDatetime | None
    last_seen_at: AwareDatetime
    last_received_at: AwareDatetime
    telemetry_seq: int
