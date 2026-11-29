"""Resolve explicit global-role policy exceptions from current public Core facts."""

from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.schemas import CurrentGlobalRoles, GlobalRoleQuery
from aris.core.contracts import DomainError
from aris.modules.nova.availability_schemas import BasicReservationRules
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_schemas import NodeQuotaRules, PolicyContract, QuotaLimit
from aris.modules.nova.policy_source import CompiledPolicy


class PolicyRoleContext(PolicyContract):
    facts: CurrentGlobalRoles
    selected_role: str | None = Field(default=None, min_length=1, max_length=128)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    def content_fingerprint(self) -> str:
        return approval_fingerprint("current_global_policy_roles", self, exclude={"fingerprint"})

    @model_validator(mode="after")
    def bound_selection(self) -> "PolicyRoleContext":
        if (
            (self.selected_role is None) != (not self.facts.matched_roles)
            or (
                self.selected_role is not None
                and self.selected_role not in self.facts.matched_roles
            )
            or self.fingerprint != self.content_fingerprint()
        ):
            raise ValueError("Selected role differs from its current bounded matches")
        return self


class RoleScopedEvidence(PolicyContract):
    role_context: PolicyRoleContext | None = None

    @model_serializer(mode="wrap")
    def omit_unassessed_roles(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = cast(dict[str, Any], handler(self))
        if self.role_context is None:
            data.pop("role_context", None)
        return data


def role_query(
    compiled: CompiledPolicy, owner: UUID, namespace: IdentityNamespace
) -> GlobalRoleQuery:
    return GlobalRoleQuery(
        user_id=owner,
        provider=namespace.provider,
        namespace=namespace.namespace,
        role_names=tuple(sorted(row.role for row in compiled.source.spec.role_overrides)),
    )


def select_role_context(compiled: CompiledPolicy, facts: CurrentGlobalRoles) -> PolicyRoleContext:
    overrides = compiled.source.spec.role_overrides
    if tuple(sorted(row.role for row in overrides)) != facts.query.role_names:
        raise DomainError("QUOTA_NOT_READY", "Current roles differ from the selected source", 503)
    selected = next((row for row in overrides if row.role in facts.matched_roles), None)
    draft = PolicyRoleContext.model_construct(
        facts=facts, selected_role=selected.role if selected else None, fingerprint="0" * 64
    )
    return PolicyRoleContext.model_validate(
        {**draft.model_dump(mode="json"), "fingerprint": draft.content_fingerprint()}
    )


@dataclass(frozen=True)
class ResolvedPolicyLimits:
    rules: BasicReservationRules
    limit: QuotaLimit


def resolve_limits(
    compiled: CompiledPolicy, node_id: str, context: PolicyRoleContext | None
) -> ResolvedPolicyLimits:
    spec = compiled.source.spec
    if not isinstance(spec.quota, NodeQuotaRules):
        raise DomainError(
            "POLICY_NOT_SUPPORTED", "Role limits require explicit per-node quota", 409
        )
    limit = next((row.limit for row in spec.quota.node_limits if row.node_id == node_id), None)
    if limit is None:
        raise DomainError("QUOTA_NOT_READY", "Selected policy has no node quota", 503)
    selected = None
    if spec.role_overrides:
        if context is None:
            raise DomainError("QUOTA_NOT_READY", "Current global role context is required", 503)
        if select_role_context(compiled, context.facts) != context:
            raise DomainError(
                "QUOTA_NOT_READY", "Selected role context differs from source priority", 503
            )
        selected = next(
            (row for row in spec.role_overrides if row.role == context.selected_role), None
        )
    elif context is not None:
        raise DomainError("QUOTA_NOT_READY", "Unrequested role context cannot alter a policy", 503)
    rules = spec.reservation.model_dump()
    if selected is not None:
        if selected.limits.quota_limit is not None:
            limit = selected.limits.quota_limit
        for key in ("max_duration_seconds", "max_concurrent_gpus"):
            if (value := getattr(selected.limits, key)) is not None:
                rules[key] = value
    return ResolvedPolicyLimits(rules=BasicReservationRules(**rules), limit=limit)
