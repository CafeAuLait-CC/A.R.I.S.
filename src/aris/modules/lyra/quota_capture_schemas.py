"""Own usage and consolidated coverage at one temporarily frozen ledger head."""

from pydantic import AwareDatetime, Field, model_validator

from aris.modules.lyra.current_period_schemas import CurrentPeriodCoverage
from aris.modules.lyra.ledger_schemas import UsageLedgerHead
from aris.modules.lyra.recorded_model_totals import RecordedModelTotals
from aris.modules.lyra.trace_consumer_schemas import canonical_trace, trace_fingerprint
from aris.modules.lyra.usage_intervals import IntervalContract


class CapturedQuotaInputs(IntervalContract):
    residency: RecordedModelTotals
    coverage: CurrentPeriodCoverage
    frozen_head: UsageLedgerHead
    captured_at: AwareDatetime
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return trace_fingerprint(
            "captured_quota_inputs", canonical_trace(self, exclude={"fingerprint"})
        )

    @model_validator(mode="after")
    def common_source(self) -> "CapturedQuotaInputs":
        raw, coverage, check = self.residency, self.coverage, self.coverage.ledger_check
        if (
            raw.owner_id != coverage.query.owner_id
            or raw.ledger != self.frozen_head
            or raw.query.node_id != coverage.query.node_id
            or (raw.query.start_at, raw.query.end_at, raw.query.timezone)
            != (coverage.query.start_at, coverage.query.end_at, coverage.query.timezone)
            or max(raw.read_at, coverage.read_at) > self.captured_at
            or check is None
            or check.anchor != self.frozen_head
            or check.checked_through != self.frozen_head
            or not check.anchor_unchanged
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Quota capture does not share its fixed owner, period and ledger head")
        return self
