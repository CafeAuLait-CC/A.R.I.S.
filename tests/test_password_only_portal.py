from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from aris.apps.api.main import create_app
from aris.apps.composition.members import (
    MemberRuntimeConfig,
    build_member_components,
    validate_member_configuration,
)
from aris.core.access.member_repo import MemberRepository
from aris.core.access.member_schemas import EditMember
from aris.core.access.models import ExternalIdentity
from aris.core.access.password_schemas import ActivatePasswordInput, SetOwnPasswordInput
from aris.core.access.schemas import ExternalSubject
from aris.core.access.session_repo import LoginRepository
from aris.core.access.sessions import LoginSessionService, secret_digest
from aris.core.config import Settings
from aris.core.contracts import DomainError
from aris.interfaces.members.api import COOKIE
from aris.interfaces.members.public import PublicPortalBoundary
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.web_paths import PUBLIC_PATHS
from tests.test_member_portal_api import ORIGIN
from tests.test_member_portal_api import portal as portal
from tests.test_member_portal_core import (
    ADMIN_TOKEN,
    MEMBER_TOKEN,
    apply,
    issue,
    register,
    revision,
)
from tests.test_member_portal_core import members as members
from tests.test_password_accounts import PASSWORD, SECOND_PASSWORD, Sender


@pytest.fixture
def password_only_portal(portal, members, settings, request):
    _, old, manager, admin = portal
    remember, public = getattr(request, "param", (True, False))
    origin = "https://platform.example.test" if public else ORIGIN
    original = old.portal.login.login(SecretStr(ADMIN_TOKEN), remember=remember)
    password_session = old.portal.accounts.set_own_password(
        original.token.get_secret_value(),
        SetOwnPasswordInput(username="admin", password=SecretStr(PASSWORD)),
        request_id="fixture-password-migration",
    )
    member = register(manager, admin)
    apply(manager, admin, [EditMember(user_id=member, login_username="member")])
    issue(manager, admin, member)
    token_session = old.portal.login.login(SecretStr(MEMBER_TOKEN), remember=True)
    config = MemberRuntimeConfig(
        namespace=manager.administration.namespace,
        node_ids=("node-a", "node-b"),
        origin=origin,
        password_only=True,
        confirmation_key=SecretStr("fixture-password-only-confirmation-123456789"),
    )
    slack = SlackSettings(_env_file=None, team_id="", signing_secret="", bot_token="")
    sender = Sender()
    components = build_member_components(
        manager.sessions,
        settings,
        slack,
        config,
        invitation_sender=sender,
        clock=old.portal.login.clock,
    )
    app_options = {"member_paths": PUBLIC_PATHS} if public else {}
    app = create_app(
        settings,
        slack,
        member_portal=components.portal,
        user_commands=components.portal.commands,
        usage_history=components.portal.usage,
        **app_options,
    )
    if public:
        app = PublicPortalBoundary(app, origin, 53387)
    return SimpleNamespace(
        app=app,
        config=config,
        old=old,
        components=components,
        manager=manager,
        admin=admin,
        member=member,
        remember=remember,
        public=public,
        origin=origin,
        path="/account" if public else "/internal/members",
        sender=sender,
        password_session=password_session,
        token_session=token_session,
        clock=members[3],
    )


def test_password_only_configuration_is_explicit_and_keeps_the_production_boundary():
    common = dict(
        namespace={"provider": "slack", "namespace": "TDEMO"},
        node_ids=("node-a",),
        confirmation_key=SecretStr("fixture-password-only-confirmation-123456789"),
    )
    bound = {
        "subject": {"provider": "slack", "namespace": "TDEMO", "external_id": "UADMIN"},
        "token": ADMIN_TOKEN,
    }
    for changed in (
        {},
        {"user_tokens": ()},
        {"password_only": True, "user_tokens": (bound,)},
        {"password_only": "true"},
    ):
        with pytest.raises(ValidationError):
            MemberRuntimeConfig(**common, **changed)
    legacy = MemberRuntimeConfig(**common, user_tokens=(bound,))
    assert "password_only" not in legacy.model_dump(mode="json")
    password = MemberRuntimeConfig(**common, password_only=True)
    assert password.user_tokens == () and "user_tokens" not in password.model_dump(mode="json")
    with pytest.raises(ValueError, match="development-only"):
        validate_member_configuration(
            Settings.model_construct(environment="production"),
            SlackSettings(_env_file=None, team_id="", signing_secret="", bot_token=""),
            password,
        )


@pytest.mark.parametrize("password_only_portal", ((True, False), (False, True)), indirect=True)
def test_password_only_keeps_password_sessions_and_slack_activation_reset(password_only_portal):
    p = password_only_portal
    login = p.components.portal.login
    assert login.password_only and login.legacy == {}
    assert p.components.portal.authenticator.development_only
    preserved = p.password_session.token.get_secret_value()
    assert login.current(preserved).remember is p.remember
    assert login.current(preserved).csrf == p.password_session.csrf
    with pytest.raises(DomainError):
        login.current(p.token_session.token.get_secret_value())
    with p.manager.sessions.begin() as db:
        stored = LoginRepository(db).user_credential(str(p.member))
        with pytest.raises(DomainError):
            login.grant_in_transaction(
                db,
                ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER"),
                stored.token_digest,
                stored.generation,
                remember=True,
            )
    with pytest.raises(ValueError):
        LoginSessionService(
            p.manager.sessions,
            p.manager.administration.namespace,
            {secret_digest(ADMIN_TOKEN): p.password_session.subject},
            password_only=True,
        )
    with TestClient(p.app, base_url=p.origin) as client:
        client.cookies.set(
            COOKIE,
            preserved,
            domain="platform.example.test" if p.public else "testserver.local",
            path="/" if p.public else "/internal",
        )
        assert client.get(p.path + "/session").json()["actor"]["role"] == "admin"
        for token in (ADMIN_TOKEN, MEMBER_TOKEN):
            failed = client.post(
                p.path + "/login", json={"credential": token}, headers={"Origin": p.origin}
            )
            assert failed.status_code == 401 and token not in failed.text
            assert login.current(preserved).principal.user_id == p.admin
        signed_in = client.post(
            p.path + "/login",
            headers={"Origin": p.origin},
            json={
                "username": "admin",
                "password": PASSWORD,
                "remember": p.remember,
            },
        )
        assert signed_in.status_code == 200
        assert ("Max-Age=604800" in signed_in.headers["set-cookie"]) is p.remember
        flags = {part.strip() for part in signed_in.headers["set-cookie"].split(";")}
        assert ("Secure" in flags) is p.public
        assert "HttpOnly;" in signed_in.headers["set-cookie"]
        assert "SameSite=strict" in signed_in.headers["set-cookie"]
        assert login.current(client.cookies[COOKIE]).principal.user_id == p.admin
    with TestClient(p.app, base_url=p.origin) as client:

        def activate(purpose, password, path):
            invited = client.post(
                p.path + "/invitation",
                headers={"Origin": p.origin},
                json={"username": "member", "purpose": purpose},
            )
            assert invited.status_code == 200
            assert p.sender.sent[-1][0].external_id == "UMEMBER"
            return client.post(
                p.path + path,
                headers={"Origin": p.origin},
                json={
                    "username": "member",
                    "challenge_id": invited.json()["challenge_id"],
                    "code": p.sender.sent[-1][1],
                    "password": password,
                    "remember": p.remember,
                },
            )

        assert activate("activate", PASSWORD, "/register").status_code == 200
        view = client.get(p.path + "/session").json()
        assert view["actor"]["role"] == "member" and view["actor"]["user_id"] == str(p.member)
        previous = client.cookies[COOKIE]
        p.clock[0] += timedelta(seconds=61)
        assert activate("reset", SECOND_PASSWORD, "/password-reset").status_code == 200
        with pytest.raises(DomainError):
            login.current(previous)
        assert login.current(client.cookies[COOKIE]).principal.user_id == p.member
        csrf = client.get(p.path + "/session").json()["csrf_token"]
        assert (
            client.post(
                p.path + "/logout", json={}, headers={"Origin": p.origin, "X-CSRF-Token": csrf}
            ).status_code
            == 200
        )
        assert (
            client.post(
                p.path + "/login",
                headers={"Origin": p.origin},
                json={
                    "username": "member",
                    "password": SECOND_PASSWORD,
                },
            ).status_code
            == 200
        )


def test_password_only_member_changes_keep_a_password_ready_administrator(password_only_portal):
    p = password_only_portal

    def edit(user, **changes):
        with p.manager.sessions() as db:
            bindings = MemberRepository(db).bindings(str(user)) if "role" in changes else ()
        return EditMember(user_id=user, previous_bindings=bindings, **changes)

    apply(p.manager, p.admin, [edit(p.member, role="admin")])
    manager = p.components.portal.members
    before = revision(manager, p.admin)
    for change in (
        edit(p.admin, role="member"),
        edit(p.admin, active=False),
    ):
        with pytest.raises(DomainError, match="administrator with a password"):
            apply(manager, p.admin, [change])
        assert revision(manager, p.admin) == before
        assert manager.identity(p.password_session.subject).role == "admin"
    with pytest.raises(DomainError, match="password-only mode"):
        issue(manager, p.admin, p.member, "replacement-legacy-token-1234567890", generation=1)
    with p.manager.sessions() as db:
        assert LoginRepository(db).user_credential(str(p.member)).generation == 1
    service = p.components.portal.accounts
    receipt = service.request_invitation(
        "member", "activate", peer="fixture", request_id="fixture-activate"
    )
    service.activate(
        ActivatePasswordInput(
            username="member",
            password=SecretStr(PASSWORD),
            challenge_id=receipt.challenge_id,
            code=SecretStr(p.sender.sent[-1][1]),
        ),
        "activate",
        peer="fixture",
        request_id="fixture-activate",
    )
    apply(manager, p.admin, [edit(p.admin, role="member")])
    with p.manager.sessions.begin() as db:
        assert MemberRepository(db).has_password_administrator(manager.administration.namespace)
        stored = LoginRepository(db).user_credential(str(p.member))
        stored.disabled_at = p.manager.login.now()
        db.flush()
        assert not MemberRepository(db).has_password_administrator(manager.administration.namespace)
        stored.disabled_at = None
        db.add(
            ExternalIdentity(
                id=str(uuid4()),
                user_id=str(p.member),
                provider="slack",
                namespace="TDEMO",
                external_id="UAMBIGUOUS",
            )
        )
        db.flush()
        assert not MemberRepository(db).has_password_administrator(manager.administration.namespace)
