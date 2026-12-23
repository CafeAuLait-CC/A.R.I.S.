"""Supported formal semantics; a valid DSL alone never activates new behavior."""

from aris.core.contracts import DomainError
from aris.modules.nova.policy_enforcement_schemas import (
    ENFORCEMENT_IMPLEMENTATION,
    PolicyEnforcementRuntime,
)
from aris.modules.nova.policy_schemas import IdleReclaim, NodeQuotaRules
from aris.modules.nova.policy_source import CompiledPolicy, compile_policy


def validate_enforcement_runtime(runtime: PolicyEnforcementRuntime) -> PolicyEnforcementRuntime:
    value = PolicyEnforcementRuntime.model_validate(runtime.model_dump(mode="json"))
    if value.implementation_ref != ENFORCEMENT_IMPLEMENTATION:
        raise ValueError("Configured formal policy implementation is unsupported")
    return value


def supported_idle_reclaim(rule: IdleReclaim) -> bool:
    # Keep the draft DSL broader than the supported, whole-minute policy.
    return rule.mode == "disabled" or (
        rule.utilization_below_percent == 1
        and all(
            60 <= seconds <= 7200 and seconds % 60 == 0
            for seconds in (rule.observation_seconds, rule.grace_seconds)
        )
    )


def require_enforcement_source(compiled: CompiledPolicy, runtime: PolicyEnforcementRuntime) -> None:
    runtime = validate_enforcement_runtime(runtime)
    if compile_policy(compiled.source) != compiled:
        raise DomainError("CONFLICT", "Formal policy compilation differs from its source", 409)
    spec = compiled.source.spec
    quota = spec.quota
    if (
        compiled.source.metadata.name != runtime.name
        or not isinstance(quota, NodeQuotaRules)
        or quota.window.kind != "calendar_week"
        or quota.window.week_starts_on != "monday"
        or not supported_idle_reclaim(spec.idle_reclaim)
        or {limit.node_id for limit in quota.node_limits}
        != {node.node_id for node in runtime.nodes}
        or any(
            node.coverage_schedule is None
            or node.coverage_schedule.calendar.timezone != spec.timezone
            for node in runtime.nodes
        )
    ):
        raise DomainError(
            "POLICY_NOT_SUPPORTED",
            "Formal policy requires supported shared reservation rules and weekly usage sources",
            409,
        )
