from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from aris.core.access.admin_schemas import IdentityNamespace
from aris.core.access.models import ExternalIdentity
from aris.core.access.schemas import ExternalSubject
from aris.core.access.session_models import LoginSession
from aris.core.access.sessions import LoginSessionService, secret_digest
from aris.core.audit import AuditEntry
from aris.core.contracts import DomainError
from aris.interfaces.members.api import COOKIE
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import ADMIN_TOKEN, MEMBER_TOKEN, NOW, issue, register
from tests.test_member_portal_core import members as members
from tests.test_public_member_portal import public_portal as public_portal


def test_sign_out_others_is_current_identity_only_bounded_and_preserves_current(members):
    manager, admin, _, clock = members
    login = manager.login
    member = register(manager, admin)
    issue(manager, admin, member)
    grants = [login.login(SecretStr(MEMBER_TOKEN), remember=True) for _ in range(24)]
    tokens = [grant.token.get_secret_value() for grant in grants]
    admin_grant = login.login(SecretStr(ADMIN_TOKEN), remember=True)
    other_subject = ExternalSubject(provider="slack", namespace="TOTHER", external_id="UOTHER")
    other = LoginSessionService(
        manager.sessions,
        IdentityNamespace(provider="slack", namespace="TOTHER"),
        {},
        clock=lambda: clock[0],
    )
    with manager.sessions.begin() as session:
        session.add(
            ExternalIdentity(id=str(uuid4()), user_id=str(member), **other_subject.model_dump())
        )
        session.flush()
        current = session.get(LoginSession, secret_digest(tokens[0]))
        other_grant = other.grant_in_transaction(
            session,
            other_subject,
            current.credential_digest,
            current.credential_generation,
            remember=True,
        )
        # Neither an expired login nor a login under another credential generation is active.
        for name, generation, expires in (
            ("expired", current.credential_generation, NOW - timedelta(seconds=1)),
            ("old-generation", current.credential_generation + 1, NOW + timedelta(hours=1)),
        ):
            session.add(
                LoginSession(
                    token_digest=secret_digest(name),
                    user_id=str(member),
                    identity_id=current.identity_id,
                    credential_generation=generation,
                    credential_digest=current.credential_digest,
                    csrf_digest="a" * 64,
                    issued_at=NOW - timedelta(hours=1),
                    expires_at=expires,
                )
            )
    view = login.browser_logins(tokens[0])
    assert view.has_more and len(view.sessions) == 21
    assert view.sessions[0].current and not any(row.current for row in view.sessions[1:])
    assert all(
        set(row) == {"issued_at", "expires_at", "current"} for row in view.model_dump()["sessions"]
    )
    assert not any(value in view.model_dump_json() for value in (str(member), str(admin), *tokens))
    assert login.logout_others(tokens[0], request_id="own-logout-others") == 23
    assert login.current(tokens[0]).principal.user_id == member
    assert not login.browser_logins(tokens[0]).has_more
    assert len(login.browser_logins(tokens[0]).sessions) == 1
    assert other.current(other_grant.token.get_secret_value()).principal.user_id == member
    assert login.current(admin_grant.token.get_secret_value()).principal.user_id == admin
    for token in tokens[1:]:
        with pytest.raises(DomainError) as error:
            login.current(token)
        assert error.value.status == 401
    assert login.logout_others(tokens[0]) == 0
    # The credential still works; a new login is not covered by an earlier sign-out.
    new = login.login(SecretStr(MEMBER_TOKEN), remember=False)
    with pytest.raises(DomainError):
        login.logout_others(tokens[1])
    assert login.current(new.token.get_secret_value()).principal.user_id == member
    with manager.sessions() as session:
        audit = session.scalar(
            select(AuditEntry).where(AuditEntry.request_id == "own-logout-others")
        )
        assert audit.actor == str(member) and audit.changes == {"revoked_count": 23}
        assert session.get(LoginSession, secret_digest("expired")).revoked_at is None
        assert session.get(LoginSession, secret_digest("old-generation")).revoked_at is None
    clock[0] += timedelta(days=8)
    with pytest.raises(DomainError):
        login.browser_logins(tokens[0])


@pytest.mark.parametrize("public", (False, True))
def test_browser_login_http_uses_original_paths_cookie_csrf_and_no_secrets(request, public, portal):
    origin = "https://platform.example.test" if public else "http://testserver"
    path = "/account" if public else "/internal/members"
    if public:
        app, components = request.getfixturevalue("public_portal")
    else:
        app, components, _, _ = portal
    login = components.portal.login
    old = login.login(SecretStr(ADMIN_TOKEN), remember=True).token.get_secret_value()
    with TestClient(app, base_url=origin) as client:
        assert client.get(path + "/session?view=logins").status_code == 401
        signed_in = client.post(
            path + "/login", json={"credential": ADMIN_TOKEN}, headers={"Origin": origin}
        )
        assert signed_in.status_code == 200
        cookie = client.cookies[COOKIE]
        current = client.get(path + "/session").json()
        headers = {"Origin": origin, "X-CSRF-Token": current["csrf_token"]}
        view = client.get(path + "/session?view=logins")
        assert view.status_code == 200 and view.headers["cache-control"] == "no-store"
        assert len(view.json()["sessions"]) == 2
        for secret in (
            cookie,
            secret_digest(cookie),
            old,
            secret_digest(old),
            ADMIN_TOKEN,
            current["csrf_token"],
        ):
            assert secret not in view.text
        for query in ("?view=logins&view=logins", "?view=other", "?view=logins&user_id=someone"):
            assert client.get(path + "/session" + query).status_code == 422
        for payload in ({"others": "true"}, {"others": True, "user_id": "someone"}):
            assert client.post(path + "/logout", json=payload, headers=headers).status_code == 422
        assert (
            client.post(
                path + "/logout", json={"others": True}, headers={"Origin": origin}
            ).status_code
            == 403
        )
        assert (
            client.post(
                path + "/logout",
                json={"others": True},
                headers={**headers, "Origin": "https://attacker.example"},
            ).status_code
            == 403
        )
        assert login.current(old)
        result = client.post(path + "/logout", json={"others": True}, headers=headers)
        assert result.json() == {"signed_out_other_sessions": True, "revoked_count": 1}
        assert "set-cookie" not in result.headers and client.cookies[COOKIE] == cookie
        assert client.get(path + "/session").json() == current
        with pytest.raises(DomainError):
            login.current(old)
        assert client.post(path + "/logout", json={}, headers=headers).json() == {
            "signed_out": True
        }
        assert client.get(path + "/session?view=logins").status_code == 401


def test_concurrent_other_session_logout_has_one_authorized_winner(members, database_url):
    if not str(database_url).startswith("postgresql"):
        pytest.skip("Native PostgreSQL directory/session lock behavior")
    manager, _, _, _ = members
    tokens = [
        manager.login.login(SecretStr(ADMIN_TOKEN), remember=True).token.get_secret_value()
        for _ in range(2)
    ]
    ready = Barrier(2)

    def attempt(token):
        ready.wait(timeout=5)
        try:
            return manager.login.logout_others(token)
        except DomainError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, tokens)) == [1, 401]
