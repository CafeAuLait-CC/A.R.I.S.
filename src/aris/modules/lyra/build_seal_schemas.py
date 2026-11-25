"""A completed build can release working proofs without changing its saved result."""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.coverage_build_schemas import completed_coverage_window_id
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class SealedBuildProof(IntervalContract):
    manifest_id: UUID
    step_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    manifest_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class CompletedBuildSeal(IntervalContract):
    plan_id: UUID
    snapshot_id: UUID
    node_id: str = Field(min_length=1, max_length=128)
    plan_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    first_revision: int = Field(ge=1, strict=True)
    proofs: tuple[SealedBuildProof, ...] = Field(min_length=1, max_length=4096)
    last_step_at: AwareDatetime
    sealed_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def through_revision(self) -> int:
        return self.first_revision + len(self.proofs) - 1

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "completed_build_seal", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def fixed_saved_result(self) -> "CompletedBuildSeal":
        if (
            self.snapshot_id != completed_coverage_window_id(self.plan_id)
            or self.sealed_at < self.last_step_at
            or len({proof.manifest_id for proof in self.proofs}) != len(self.proofs)
            or any(
                proof.manifest_id != uuid5(self.plan_id, "coverage-source:" + str(revision))
                for revision, proof in enumerate(self.proofs, self.first_revision)
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Completed build seal differs from its fixed proof set")
        return self


def pack_build_proofs(proofs: tuple[SealedBuildProof, ...]) -> bytes:
    return b"".join(
        proof.manifest_id.bytes
        + bytes.fromhex(proof.step_fingerprint)
        + bytes.fromhex(proof.manifest_fingerprint)
        for proof in proofs
    )


def unpack_build_proofs(packed: bytes) -> tuple[SealedBuildProof, ...]:
    if not 80 <= len(packed) <= 4096 * 80 or len(packed) % 80:
        raise ValueError("Invalid completed proof seal size")
    return tuple(
        SealedBuildProof(
            manifest_id=UUID(bytes=packed[offset : offset + 16]),
            step_fingerprint=packed[offset + 16 : offset + 48].hex(),
            manifest_fingerprint=packed[offset + 48 : offset + 80].hex(),
        )
        for offset in range(0, len(packed), 80)
    )


class RetireBuildProofs(IntervalContract):
    id: UUID
    plan_id: UUID
    expected_seal_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    first_revision: int = Field(ge=1, strict=True)
    through_revision: int = Field(ge=1, strict=True)

    @model_validator(mode="after")
    def bounded_range(self) -> "RetireBuildProofs":
        if not 1 <= self.through_revision - self.first_revision + 1 <= 128:
            raise ValueError("Retirement requires at most 128 consecutive build proofs")
        return self


class BuildProofRetirementReceipt(IntervalContract):
    id: UUID
    plan_id: UUID
    first_revision: int
    through_revision: int
    retired_steps: int
    retired_manifests: int
    duplicate: bool


class BuildProofMaintenanceContext(IntervalContract):
    actor: Literal["system:lyra-maintenance"] = "system:lyra-maintenance"
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")


class SealCompletedBuild(IntervalContract):
    plan_id: UUID
    expected_snapshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    before: AwareDatetime
    timezone: str = Field(min_length=1, max_length=128)


class CompletedBuildMaintenanceStatus(IntervalContract):
    plan_id: UUID
    state: Literal["needs_seal", "pending", "complete", "empty"]
    next_batch: RetireBuildProofs | None = None

    @model_validator(mode="after")
    def exact_action(self) -> "CompletedBuildMaintenanceStatus":
        if (self.state == "pending") != (self.next_batch is not None) or (
            self.next_batch is not None and self.next_batch.plan_id != self.plan_id
        ):
            raise ValueError("Completed build maintenance action differs")
        return self
