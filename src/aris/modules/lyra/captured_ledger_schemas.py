"""Fixed, scope-bound checks for ledger changes after reporting captures."""

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class CapturedLedgerWindow(IntervalContract):
    gpu_uuid: str = Field(min_length=1, max_length=128)
    start_at: AwareDatetime
    end_at: AwareDatetime
    head: UsageLedgerHead

    @model_validator(mode="after")
    def positive(self) -> "CapturedLedgerWindow":
        if self.start_at >= self.end_at:
            raise ValueError("Captured ledger window must have positive duration")
        return self


class CapturedLedgerCheck(IntervalContract):
    node_id: str
    start_at: AwareDatetime
    end_at: AwareDatetime
    configuration_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    captures_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    captures: int = Field(ge=0, le=32768, strict=True)
    anchor: UsageLedgerHead
    checked_through: UsageLedgerHead
    sources_unchanged: bool = Field(strict=True)
    anchor_unchanged: bool = Field(strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "captured_ledger_check", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def bound_scope(self) -> "CapturedLedgerCheck":
        if (
            self.start_at >= self.end_at
            or self.node_id != self.anchor.node_id
            or self.node_id != self.checked_through.node_id
            or self.anchor.revision > self.checked_through.revision
            or (
                self.anchor.revision == self.checked_through.revision
                and (self.anchor != self.checked_through or not self.anchor_unchanged)
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Captured ledger check differs from its fixed node and heads")
        return self
