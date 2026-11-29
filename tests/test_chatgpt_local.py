"""Real loopback callback listener, with synthetic JWTs and mocked provider HTTP only."""

from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
import pytest

from aris.core.contracts import DomainError
from aris.intelligence.chatgpt_local import ChatGPTLocal
from tests.test_chatgpt_oauth import oauth as oauth
from tests.test_chatgpt_oauth import signing_key as signing_key


def start(oauth):
    local = ChatGPTLocal(oauth.service)
    owner, connection = oauth.owner, uuid4()
    checks = []
    flow = local.start(owner, connection, lambda: checks.append(True))
    query = parse_qs(urlsplit(flow.authorization_url).query)
    oauth.nonce = query["nonce"][0]
    return local, flow, query, checks


def callback(query, **updates):
    params = {
        "code": "test-code",
        "state": query["state"][0],
        "client_id": "issued-client",
        **updates,
    }
    return query["redirect_uri"][0] + "?" + urlencode(params)


def test_loopback_rejects_foreign_host_duplicate_state_then_completes_and_closes(oauth):
    local, flow, query, checks = start(oauth)
    try:
        with httpx.Client(trust_env=False) as browser:
            url = callback(query)
            assert browser.get(url, headers={"Host": "foreign.invalid"}).status_code == 400
            assert browser.get(url + "&state=duplicate").status_code == 400
            assert browser.get(callback(query, state="wrong" * 12)).status_code == 400
            assert browser.get(callback(query, iss="https://other.invalid")).status_code == 400
            assert not oauth.token_calls()
            response = browser.get(
                callback(
                    query,
                    iss="https://auth.openai.com",
                    session_state="opaque-session",
                    extra="ignored-extension",
                )
            )
            assert response.status_code == 200 and "Connected" in response.text
            assert response.headers["referrer-policy"] == "no-referrer"
            assert "test-code" not in response.text and "access-one" not in response.text
            assert local.view(oauth.owner, flow.connection_id).flow.state == "connected"
            assert len(checks) == 4
            with pytest.raises(httpx.ConnectError):
                browser.get(url, timeout=1)
        assert local.view(oauth.owner, flow.connection_id).connected
        with pytest.raises(DomainError):
            local.cancel(uuid4(), flow.flow_id)
    finally:
        local.close()


def test_cancel_expiry_and_revoked_aris_login_never_exchange_code(oauth):
    local, flow, query, _ = start(oauth)
    try:
        assert local.cancel(oauth.owner, flow.flow_id).state == "cancelled"
        flow = local.start(oauth.owner, flow.connection_id, lambda: None)
        local._expire(oauth.owner, flow.flow_id)
        assert local.view(oauth.owner, flow.connection_id).flow.state == "expired"
        allowed = [True]

        def verify():
            if not allowed[0]:
                raise DomainError("PERMISSION_DENIED", "Login expired", 403)

        flow = local.start(oauth.owner, flow.connection_id, verify)
        query = parse_qs(urlsplit(flow.authorization_url).query)
        oauth.nonce = query["nonce"][0]
        allowed[0] = False
        with httpx.Client(trust_env=False) as browser:
            assert browser.get(callback(query)).status_code == 400
        assert not oauth.token_calls()
        assert local.view(oauth.owner, flow.connection_id).flow.state == "failed"
    finally:
        local.close()
