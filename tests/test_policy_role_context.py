from uuid import uuid4

import pytest

from aris.core.access.schemas import CurrentGlobalRoles, GlobalRoleQuery
from aris.core.contracts import DomainError
from aris.modules.nova.policy_role_context import (
    PolicyRoleContext,
    resolve_limits,
    select_role_context,
)
from aris.modules.nova.policy_source import compile_policy
from tests.test_policy_source import override, parse, policy


def test_current_global_role_priority_uses_one_override_and_validates_its_source():
    source = compile_policy(
        parse(
            policy(
                quota={
                    "scope": "per_node",
                    "basis": "actual_gpu_usage",
                    "window": {"kind": "calendar_week", "week_starts_on": "monday"},
                    "node_limits": [
                        {"node_id": "node-a", "limit": {"kind": "limited", "gpu_seconds": 7200}}
                    ],
                },
                role_overrides=[
                    override("member", 1, max_duration_seconds=14400, max_concurrent_gpus=8),
                    override("admin", 2, quota_limit={"kind": "unlimited"}),
                ],
            )
        )
    )
    facts = CurrentGlobalRoles(
        query=GlobalRoleQuery(
            user_id=uuid4(), provider="slack", namespace="TTEST", role_names=("admin", "member")
        ),
        directory_revision=1,
        matched_roles=("admin", "member"),
    )
    context = select_role_context(source, facts)
    effective = resolve_limits(source, "node-a", context)
    assert context.selected_role == "admin" and effective.limit.kind == "unlimited"
    assert (
        effective.rules.max_duration_seconds == source.source.spec.reservation.max_duration_seconds
    )
    assert effective.rules.max_concurrent_gpus == source.source.spec.reservation.max_concurrent_gpus
    empty = select_role_context(source, facts.model_copy(update={"matched_roles": ()}))
    assert (
        empty.selected_role is None
        and resolve_limits(source, "node-a", empty).limit.gpu_seconds == 7200
    )
    tampered = context.model_copy(update={"selected_role": "member"})
    tampered = PolicyRoleContext.model_validate(
        {**tampered.model_dump(mode="json"), "fingerprint": tampered.content_fingerprint()}
    )
    with pytest.raises(DomainError, match="source priority"):
        resolve_limits(source, "node-a", tampered)
