from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from aris.core.access.admin_repo import AccessAdministrationRepository
from aris.core.access.admin_schemas import AdministrationBatch, AdministrationContext, BindRole
from aris.core.access.member_schemas import EditMember
from aris.core.access.schemas import GlobalRoleQuery
from aris.core.access.service import AccessService
from aris.core.contracts import DomainError
from tests.test_member_portal_core import GLOBAL, apply, register
from tests.test_member_portal_core import members as members


def query(user, **kwargs):
    return GlobalRoleQuery(
        user_id=user, provider="slack", namespace="TDEMO", role_names=("admin", "member"), **kwargs
    )


def bind(manager, admin, user, *, global_role):
    return manager.administration.apply(
        AdministrationContext(
            actor_id=admin, request_id="fixture-role-context", reason="Explicit test role"
        ),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=user,
                    role_name="admin",
                    scope=GLOBAL if global_role else {"type": "node", "id": "node-a"},
                    present=True,
                ),
            )
        ),
    )


def test_current_global_roles_are_workspace_active_and_bounded_facts(members):
    manager, admin, *_ = members
    user = register(manager, admin)
    reader = AccessService(manager.sessions)
    assert reader.global_roles(query(user)).matched_roles == ("member",)
    bind(manager, admin, user, global_role=False)
    assert reader.global_roles(query(user)).matched_roles == ("member",), (
        "A node admin role is not a global exception"
    )
    bind(manager, admin, user, global_role=True)
    assert reader.global_roles(query(user)).matched_roles == ("admin", "member")
    with pytest.raises(DomainError) as wrong:
        reader.global_roles(query(user).model_copy(update={"namespace": "OTHER"}))
    assert wrong.value.code == "DEPENDENCY_UNAVAILABLE"
    apply(manager, admin, (EditMember(user_id=user, active=False),))
    with pytest.raises(DomainError) as inactive:
        reader.global_roles(query(user))
    assert inactive.value.code == "PERMISSION_DENIED"
    for names in (("member", "admin"), ("member", "member"), ()):
        with pytest.raises(ValidationError):
            GlobalRoleQuery(user_id=user, provider="slack", namespace="TDEMO", role_names=names)


def test_global_role_reads_work_in_postgres_read_only_but_freeze_requires_current_transaction(
    members,
):
    manager, admin, *_ = members
    if manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL read-only and isolation")
    reader = AccessService(manager.sessions)
    with manager.sessions.begin() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        assert reader.global_roles_in_transaction(db, query(admin)).matched_roles == ("admin",)
    with manager.sessions.begin() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        with pytest.raises(DomainError) as stale:
            reader.global_roles_in_transaction(db, query(admin), freeze=True)
        assert stale.value.code == "DEPENDENCY_UNAVAILABLE"


def test_role_freeze_holds_public_administrator_change_until_decision_finishes(
    members, monkeypatch
):
    manager, admin, *_ = members
    if manager.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("requires shared directory row locks")
    user = register(manager, admin)
    reader = AccessService(manager.sessions)
    entered = Event()
    original = AccessAdministrationRepository.lock_directory

    def lock(repo):
        entered.set()
        return original(repo)

    monkeypatch.setattr(AccessAdministrationRepository, "lock_directory", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with manager.sessions.begin() as db:
            before = reader.global_roles_in_transaction(db, query(user), freeze=True)
            future = pool.submit(bind, manager, admin, user, global_role=True)
            assert entered.wait(timeout=5) and not future.done()
            assert reader.global_roles_in_transaction(db, query(user)) == before
        assert future.result(timeout=5).changed
    assert reader.global_roles(query(user)).matched_roles == ("admin", "member")
