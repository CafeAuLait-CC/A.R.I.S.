"""Grant choices change reservation authority, never account role or usage visibility."""

import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr

from aris.core.access.admin_schemas import (
    AdministrationBatch,
    AdministrationContext,
    BindRole,
    DefineRole,
    UpdateUser,
)
from aris.core.access.administration import AccessAdministrationService
from aris.core.access.schemas import AccessRequest, AccessScope
from aris.core.commands.schemas import ActorContext, CommandContext, CommandRequest, ConfirmCommand
from aris.core.commands.service import CommandService
from aris.core.contracts import DomainError
from aris.modules.nova.node_access_commands import ManageNodeReservationAccessCommand
from aris.modules.nova.node_access_schemas import ManageNodeReservationAccess, NodeAccessSelection
from aris.modules.nova.node_access_service import (
    CAPABILITIES,
    NODE_PERMISSIONS,
    OWNER_PERMISSIONS,
    NodeReservationAccessService,
)
from tests.test_member_portal_core import GLOBAL, register
from tests.test_member_portal_core import members as members


@pytest.fixture
def node_access(members):
    manager, admin, _, clock = members
    users = tuple(
        register(manager, admin, "UMEMBER" + str(i), username="linux-member-" + str(i))
        for i in range(2)
    )
    administration = AccessAdministrationService(
        manager.sessions,
        manager.administration.namespace,
        scopes=manager.administration.scopes,
        permission_catalog=CAPABILITIES,
        clock=lambda: clock[0],
    )
    service = NodeReservationAccessService(administration, ("node-a", "node-b"))
    commands = CommandService(
        manager.sessions,
        (ManageNodeReservationAccessCommand(service),),
        confirmation_key=SecretStr("fixture-node-access-confirmation-123456789"),
        clock=lambda: clock[0],
    )
    return SimpleNamespace(
        manager=manager, admin=admin, users=users, clock=clock, service=service, commands=commands
    )


def view(state, users=None, actor=None):
    with state.manager.sessions() as db:
        return state.service.read_in_transaction(
            db,
            ActorContext(actor_id=actor or state.admin, request_id="fixture-node-access-read"),
            users or state.users,
        )


def proposal(state, choices, current=None):
    current = current or view(state, tuple(choices))
    values = {m.user_id: m for m in current.members}
    query = ManageNodeReservationAccess(
        expected_revision=current.revision,
        policy_fingerprint=current.policy_fingerprint,
        changes=tuple(
            NodeAccessSelection(
                user_id=user,
                node_ids=tuple(sorted(nodes)),
                expected_fingerprint=values[user].fingerprint,
            )
            for user, nodes in choices.items()
        ),
    )
    return state.commands.execute(
        CommandContext(
            actor_id=state.admin,
            request_id="fixture-node-access-change",
            idempotency_key=str(uuid4()),
        ),
        CommandRequest(
            command="identity.manage_node_reservations",
            scope=GLOBAL,
            parameters=query.model_dump(mode="json"),
        ),
    )


def confirm(state, pending):
    return state.commands.confirm(
        ActorContext(actor_id=state.admin, request_id="fixture-node-access-confirm"),
        ConfirmCommand(command_id=pending.command_id, proof=pending.proof),
    )


def allowed(state, user, permission, scope):
    try:
        state.manager.access.require_permission(
            AccessRequest(user_id=user, permission=permission, scope=scope)
        )
    except DomainError as error:
        assert error.code == "PERMISSION_DENIED"
        return False
    return True


def test_confirmed_batch_and_revocation_preserve_member_role_and_owned_history(node_access):
    p = node_access
    one, two = p.users
    initial = view(p)
    assert all(not node.selected for member in initial.members for node in member.nodes)
    pending = proposal(p, {one: ("node-a",), two: ("node-b",)}, initial)
    assert pending.state == "awaiting_confirmation" and view(p) == initial
    result = confirm(p, pending)
    assert result.state == "succeeded" and result.result["changed"]
    assert confirm(p, pending).result == result.result
    for user, node in ((one, "node-a"), (two, "node-b")):
        assert allowed(p, user, "reservation.create", AccessScope(type="node", id=node))
        assert allowed(p, user, "reservation.extend", AccessScope(type="node", id=node))
        assert all(allowed(p, user, permission, GLOBAL) for permission in OWNER_PERMISSIONS)
        assert not allowed(p, user, "identity.manage", GLOBAL) and not allowed(
            p, user, "usage.read_all", AccessScope(type="node", id=node)
        )
        assert p.manager.summaries(p.admin, (user,))[0].role == "member"
    assert not allowed(p, one, "reservation.create", AccessScope(type="node", id="node-b"))
    confirm(p, proposal(p, {one: ()}))
    assert not allowed(p, one, "reservation.create", AccessScope(type="node", id="node-a"))
    assert not allowed(p, one, "reservation.extend", AccessScope(type="node", id="node-a"))
    assert all(allowed(p, one, permission, GLOBAL) for permission in OWNER_PERMISSIONS)
    assert allowed(p, two, "reservation.create", AccessScope(type="node", id="node-b"))
    # Exact pre-existing trial grants are normalized only when this member is saved.
    p.service.administration.apply(
        AdministrationContext(
            actor_id=p.admin,
            request_id="fixture-legacy-grants",
            reason="Prepare an existing trial grant",
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="reservation_trial_member", permissions=NODE_PERMISSIONS),
                DefineRole(name="reservation_trial_reader", permissions=OWNER_PERMISSIONS),
                BindRole(
                    user_id=two,
                    role_name="reservation_trial_member",
                    scope=AccessScope(type="node", id="node-b"),
                    present=True,
                ),
                BindRole(
                    user_id=two, role_name="reservation_trial_reader", scope=GLOBAL, present=True
                ),
            )
        ),
    )
    confirm(p, proposal(p, {two: ("node-a", "node-b")}))
    bindings = p.manager.summaries(p.admin, (two,))[0].bindings
    assert all(not v.role_name.startswith("reservation_trial_") for v in bindings)
    assert {v.scope.id for v in bindings if v.role_name == "reservation_member"} == {
        "node-a",
        "node-b",
    }


def test_access_batch_rolls_back_and_old_confirmation_cannot_overwrite_a_new_directory(
    node_access, monkeypatch
):
    p = node_access
    one, two = p.users
    initial = view(p)
    pending = proposal(p, {one: ("node-a",), two: ("node-b",)}, initial)
    original = p.service.administration.apply_in_transaction
    calls = []
    with monkeypatch.context() as patch:

        def fail_later(*args, **kwargs):
            calls.append(True)
            if len(calls) == 3:
                raise DomainError("DEPENDENCY_UNAVAILABLE", "fixture later batch", 503)
            return original(*args, **kwargs)

        patch.setattr(p.service.administration, "apply_in_transaction", fail_later)
        with pytest.raises(DomainError):
            confirm(p, pending)
    assert len(calls) == 3 and view(p) == initial
    old = proposal(p, {one: ("node-a",)}, initial)
    confirm(p, proposal(p, {two: ("node-b",)}, initial))
    with pytest.raises(DomainError) as stale:
        confirm(p, old)
    assert stale.value.code == "CONFLICT" and not allowed(
        p, one, "reservation.create", AccessScope(type="node", id="node-a")
    )
    with pytest.raises(DomainError) as member:
        view(p, actor=one)
    assert member.value.status == 403


def test_extra_role_permissions_and_suspended_members_are_not_silently_overwritten(node_access):
    p = node_access
    one, two = p.users
    p.service.administration.apply(
        AdministrationContext(
            actor_id=p.admin,
            request_id="fixture-extra-role",
            reason="Prepare an independently controlled node grant",
        ),
        AdministrationBatch(
            changes=(
                DefineRole(name="external_reservation_grant", permissions=("reservation.create",)),
                BindRole(
                    user_id=one,
                    role_name="external_reservation_grant",
                    scope=AccessScope(type="node", id="node-a"),
                    present=True,
                ),
            )
        ),
    )
    current = view(p)
    row = next(v for v in current.members if v.user_id == one)
    assert not row.nodes[0].editable and row.nodes[0].selected
    with pytest.raises(DomainError) as external:
        confirm(p, proposal(p, {one: ()}, current))
    assert external.value.code == "CONFLICT" and allowed(
        p, one, "reservation.create", AccessScope(type="node", id="node-a")
    )
    p.manager.administration.apply(
        AdministrationContext(
            actor_id=p.admin, request_id="fixture-suspend", reason="Suspend test member"
        ),
        AdministrationBatch(
            changes=(
                UpdateUser(
                    user_id=two,
                    profile={"display_name": "Suspended", "timezone": "UTC"},
                    status="suspended",
                ),
            )
        ),
    )
    with pytest.raises(DomainError) as suspended:
        confirm(p, proposal(p, {two: ("node-b",)}))
    assert suspended.value.code == "VALIDATION_ERROR"
    p.service.administration.apply(
        AdministrationContext(
            actor_id=p.admin,
            request_id="fixture-role-collision",
            reason="Test mismatched managed role",
        ),
        AdministrationBatch(
            changes=(DefineRole(name="reservation_member", permissions=("reservation.create",)),)
        ),
    )
    with pytest.raises(DomainError) as collision:
        view(p)
    assert collision.value.code == "CONFIGURATION_ERROR"


@pytest.mark.skipif(
    not os.environ.get("ARIS_TEST_DATABASE_URL"), reason="PostgreSQL directory writer serialization"
)
def test_concurrent_confirmations_choose_one_current_access_revision(node_access):
    p = node_access
    one, two = p.users
    initial = view(p)
    pending = (proposal(p, {one: ("node-a",)}, initial), proposal(p, {two: ("node-b",)}, initial))

    def run(value):
        try:
            return confirm(p, value).state
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, pending)) == ["CONFLICT", "succeeded"]
    assert sum(node.selected for member in view(p).members for node in member.nodes) == 1
