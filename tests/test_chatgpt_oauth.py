"""Real JWT verification and encrypted files with mocked OAuth network endpoints."""

import base64
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from aris.intelligence.chatgpt_oauth import ChatGPTOAuth
from aris.intelligence.chatgpt_schemas import ChatGPTCallback
from aris.intelligence.credential_vault import CredentialUnavailable, PrivateModelVault
from aris.intelligence.oidc import DISCOVERY, ISSUER, JWKS, OAuthUnavailable, OpenAIOIDC


@pytest.fixture(scope="module")
def signing_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return key, {**jwk, "kid": "test-signing-key", "use": "sig", "alg": "RS256"}


class OAuthFixture:
    def __init__(self, tmp_path, signing_key):
        self.key, self.jwk = signing_key
        self.now = datetime.now(UTC)
        self.clock = self.now
        self.owner = uuid4()
        self.calls = []
        self.nonce = None
        self.subject = "account-one"
        self.scope = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
        self.revocation_status = 200
        self.token_status = 200
        self.catalog_padding = 0
        self.client = httpx.Client(transport=httpx.MockTransport(self.respond))
        self.vault = PrivateModelVault(tmp_path / "models", create=True)
        self.service = ChatGPTOAuth(self.vault, self.client, clock=lambda: self.clock)

    def token(self, *, nonce=None, subject=None, audience="issued-client"):
        return jwt.encode(
            {
                "iss": ISSUER,
                "aud": audience,
                "sub": subject or self.subject,
                "iat": self.now,
                "exp": self.now + timedelta(hours=1),
                "nonce": nonce or self.nonce,
                "email": "test@example.invalid",
            },
            self.key,
            algorithm="RS256",
            headers={"kid": self.jwk["kid"]},
        )

    def respond(self, request):
        self.calls.append(request)
        if str(request.url) == JWKS:
            return httpx.Response(200, json={"keys": [self.jwk]})
        if str(request.url) == DISCOVERY:
            return httpx.Response(
                200, json={"issuer": ISSUER, "revocation_endpoint": ISSUER + "/oauth/revoke"}
            )
        if request.url.path == "/oauth/revoke":
            return httpx.Response(self.revocation_status)
        if request.url.path == "/v1/models":
            assert request.headers["authorization"].startswith("Bearer access-")
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "slug": "fixture-model-b",
                            "display_name": "Fixture B",
                            "visibility": "list",
                            "base_instructions": "x" * self.catalog_padding,
                        },
                        {"slug": "hidden", "display_name": "Hidden", "visibility": "hidden"},
                        {
                            "slug": "fixture-model-a",
                            "display_name": "Fixture A",
                            "visibility": "list",
                            "base_instructions": "x" * self.catalog_padding,
                        },
                    ]
                },
            )
        assert request.url.path == "/api/accounts/oauth/token"
        body = parse_qs(request.content.decode())
        if self.token_status != 200:
            return httpx.Response(self.token_status, json={"error": "invalid_grant"})
        if body["grant_type"] == ["refresh_token"]:
            assert "scope" not in body
            assert body["refresh_token"] == ["refresh-one"]
            return httpx.Response(
                200,
                json={
                    "access_token": "access-two",
                    "refresh_token": "refresh-two",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": self.scope,
                },
            )
        return httpx.Response(
            200,
            json={
                "access_token": "access-one",
                "refresh_token": "refresh-one",
                "id_token": self.token(),
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": self.scope,
            },
        )

    def start(self, *, connection_id=None):
        start = self.service.start(
            self.owner, "http://127.0.0.1:53387/ai/oauth/callback", connection_id=connection_id
        )
        query = parse_qs(urlsplit(start.authorization_url).query)
        self.nonce = query["nonce"][0]
        return start, query

    def finish(self, start, query, **updates):
        return self.service.finish(
            self.owner,
            start.attempt_id,
            ChatGPTCallback.model_validate(
                {
                    "state": query["state"][0],
                    "code": "test-code",
                    "client_id": "issued-client",
                    **updates,
                }
            ),
        )

    def token_calls(self):
        return [call for call in self.calls if call.url.path == "/api/accounts/oauth/token"]


@pytest.fixture
def oauth(tmp_path, signing_key):
    value = OAuthFixture(tmp_path, signing_key)
    yield value
    value.client.close()


def test_private_vault_is_encrypted_owner_bound_and_host_identity_survives_restart(tmp_path):
    directory = tmp_path / "models"
    owner, record = uuid4(), uuid4()
    vault = PrivateModelVault(directory, create=True)
    with vault.locked(record):
        vault.write(owner, record, {"api_key": "private-test-secret"})
    assert "private-test-secret" not in (directory / (str(record) + ".credential")).read_text()
    again = PrivateModelVault(directory)
    assert (
        again.host_id == vault.host_id
        and again.read(owner, record)["api_key"] == "private-test-secret"
    )
    with pytest.raises(CredentialUnavailable):
        again.read(uuid4(), record)
    assert all(os.stat(file).st_mode & 0o777 == 0o600 for file in directory.iterdir())
    again.delete(owner, record)
    assert again.read(owner, record) is None


def test_vault_rejects_insecure_files_symlinks_and_replacing_a_missing_key(tmp_path):
    owner, record = uuid4(), uuid4()
    vault = PrivateModelVault(tmp_path / "models", create=True)
    vault.write(owner, record, {"token": "test"})
    path = vault.directory / (str(record) + ".credential")
    path.chmod(0o644)
    with pytest.raises(CredentialUnavailable):
        vault.read(owner, record)
    path.chmod(0o600)
    linked = uuid4()
    (vault.directory / (str(linked) + ".credential")).symlink_to(path)
    with pytest.raises(OSError):
        vault.read(owner, linked)
    (vault.directory / "key").unlink()
    with pytest.raises(CredentialUnavailable):
        PrivateModelVault(vault.directory, create=True)


def test_oauth_registers_issued_client_validates_real_jwt_and_keeps_tokens_out_of_view(oauth):
    start, query = oauth.start()
    assert query["client_id"] == ["dynamic_agent_client"]
    assert query["agent_name_hint"] == ["A.R.I.S."]
    assert query["ext_agent_host_id"] == [oauth.vault.host_id]
    view = oauth.finish(start, query)
    sent = parse_qs(oauth.token_calls()[0].content.decode())
    assert sent["client_id"] == ["issued-client"] and "client_secret" not in sent
    verifier = sent["code_verifier"][0]
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    assert query["code_challenge"] == [challenge]
    assert sent["redirect_uri"] == query["redirect_uri"]
    assert view.subject == "account-one" and view.client_id == "issued-client"
    assert "access-one" not in view.model_dump_json() and "refresh-one" not in repr(view)
    assert (
        oauth.service.access_token(oauth.owner, start.connection_id).get_secret_value()
        == "access-one"
    )
    assert oauth.vault.read(oauth.owner, start.attempt_id) is None


def test_state_replay_and_dynamic_client_are_rejected_before_exchange(oauth):
    start, query = oauth.start()
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query, state="x" * 43)
    assert not oauth.token_calls()
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query, client_id="dynamic_agent_client")
    assert not oauth.token_calls()
    oauth.finish(start, query)
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query)
    assert len(oauth.token_calls()) == 1


def test_wrong_nonce_or_missing_plan_permission_never_replaces_credentials(oauth):
    start, query = oauth.start()
    oauth.nonce = "wrong-nonce"
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query)
    assert oauth.vault.read(oauth.owner, start.connection_id) is None
    assert any(call.url.path == "/oauth/revoke" for call in oauth.calls)
    start, query = oauth.start()
    oauth.scope = "openid profile email"
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query)
    assert oauth.vault.read(oauth.owner, start.connection_id) is None


def test_returning_connection_requires_same_client_and_verified_subject(oauth):
    start, query = oauth.start()
    oauth.finish(start, query)
    again, query = oauth.start(connection_id=start.connection_id)
    assert query["client_id"] == ["issued-client"] and "agent_name_hint" not in query
    with pytest.raises(OAuthUnavailable):
        oauth.finish(again, query, client_id="another-client")
    oauth.subject = "account-two"
    with pytest.raises(OAuthUnavailable):
        oauth.finish(again, query)
    assert (
        oauth.service.access_token(oauth.owner, start.connection_id).get_secret_value()
        == "access-one"
    )


def test_rotation_is_serialized_and_latest_tokens_survive_restart(oauth):
    start, query = oauth.start()
    oauth.finish(start, query)
    oauth.clock += timedelta(seconds=3590)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: oauth.service.access_token(
                    oauth.owner, start.connection_id
                ).get_secret_value(),
                range(2),
            )
        )
    assert results == ["access-two", "access-two"] and len(oauth.token_calls()) == 2
    restarted = ChatGPTOAuth(
        PrivateModelVault(oauth.vault.directory), oauth.client, clock=lambda: oauth.clock
    )
    assert (
        restarted.access_token(oauth.owner, start.connection_id).get_secret_value() == "access-two"
    )


def test_sign_out_clears_local_tokens_even_if_remote_revocation_is_unavailable(oauth):
    start, query = oauth.start()
    oauth.finish(start, query)
    oauth.revocation_status = 503
    assert oauth.service.sign_out(oauth.owner, start.connection_id) is False
    with pytest.raises(OAuthUnavailable):
        oauth.service.access_token(oauth.owner, start.connection_id)
    again, query = oauth.start(connection_id=start.connection_id)
    assert query["client_id"] == ["issued-client"] and "id_token_hint" not in query
    assert again.connection_id == start.connection_id


def test_expired_or_superseded_attempt_does_not_exchange_a_code(oauth):
    start, query = oauth.start()
    oauth.clock += timedelta(minutes=10)
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query)
    assert not oauth.token_calls()
    oauth.clock = oauth.now
    start, query = oauth.start()
    oauth.finish(start, query)
    again, query = oauth.start(connection_id=start.connection_id)
    oauth.service.sign_out(oauth.owner, start.connection_id)
    with pytest.raises(OAuthUnavailable):
        oauth.finish(again, query)
    assert len(oauth.token_calls()) == 1


def test_oidc_checks_signature_issuer_audience_expiry_nonce_and_key_rotation(oauth):
    verifier = OpenAIOIDC(oauth.client)
    oauth.nonce = "nonce"
    token = oauth.token()
    assert (
        verifier.validate(SecretStr(token), "issued-client", nonce=SecretStr("nonce"))["sub"]
        == "account-one"
    )
    for key, value in [
        ("iss", "https://untrusted.invalid"),
        ("aud", "other-client"),
        ("exp", int((oauth.now - timedelta(minutes=2)).timestamp())),
        ("nonce", "wrong"),
    ]:
        claims = jwt.decode(token, options={"verify_signature": False})
        claims[key] = value
        bad = jwt.encode(claims, oauth.key, algorithm="RS256", headers={"kid": oauth.jwk["kid"]})
        with pytest.raises(OAuthUnavailable):
            verifier.validate(SecretStr(bad), "issued-client", nonce=SecretStr("nonce"))
    oauth.jwk["kid"] = "rotated-key"
    assert (
        verifier.validate(SecretStr(oauth.token()), "issued-client", nonce=SecretStr("nonce"))[
            "sub"
        ]
        == "account-one"
    )
    assert len([call for call in oauth.calls if str(call.url) == JWKS]) == 2


def test_failed_code_exchange_retains_issued_client_for_fresh_pkce_attempt(oauth):
    start, query = oauth.start()
    oauth.token_status = 400
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query)
    assert oauth.vault.read(oauth.owner, start.connection_id) is None
    retry, fresh = oauth.start(connection_id=start.connection_id)
    assert fresh["client_id"] == ["issued-client"] and "agent_name_hint" not in fresh
    assert fresh["state"] != query["state"] and fresh["code_challenge"] != query["code_challenge"]
    oauth.token_status = 200
    assert oauth.finish(retry, fresh).subject == "account-one"


def test_definitive_refresh_rejection_clears_tokens_but_transient_failure_does_not(oauth):
    start, query = oauth.start()
    oauth.finish(start, query)
    oauth.clock += timedelta(seconds=3590)
    oauth.token_status = 503
    with pytest.raises(OAuthUnavailable):
        oauth.service.access_token(oauth.owner, start.connection_id)
    assert oauth.service.view(oauth.owner, start.connection_id) is not None
    oauth.token_status = 400
    with pytest.raises(OAuthUnavailable):
        oauth.service.access_token(oauth.owner, start.connection_id)
    count = len(oauth.token_calls())
    with pytest.raises(OAuthUnavailable):
        oauth.service.access_token(oauth.owner, start.connection_id)
    assert len(oauth.token_calls()) == count
    assert oauth.service.view(oauth.owner, start.connection_id) is None
    _, fresh = oauth.start(connection_id=start.connection_id)
    assert fresh["client_id"] == ["issued-client"]


def test_invalid_rotated_scopes_require_new_sign_in_and_unicode_state_is_safe(oauth):
    start, query = oauth.start()
    with pytest.raises(OAuthUnavailable):
        oauth.finish(start, query, state="不正确的状态" * 10)
    oauth.finish(start, query)
    oauth.clock += timedelta(seconds=3590)
    oauth.scope = "openid profile email"
    with pytest.raises(OAuthUnavailable):
        oauth.service.access_token(oauth.owner, start.connection_id)
    assert oauth.service.view(oauth.owner, start.connection_id) is None
    assert any(call.url.path == "/oauth/revoke" for call in oauth.calls)
    for uri in ["http://127.0.0.1:0/ai/oauth/callback", "http://127.0.0.1:99999/ai/oauth/callback"]:
        with pytest.raises(ValueError):
            oauth.service.start(oauth.owner, uri)
