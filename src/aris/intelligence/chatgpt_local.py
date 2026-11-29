"""User-initiated loopback OAuth listeners and account-specific model choices."""

import json
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import RLock, Thread, Timer
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
from pydantic import ValidationError

from aris.core.contracts import DomainError
from aris.intelligence.chatgpt_oauth import CALLBACK_PATH, ChatGPTOAuth
from aris.intelligence.chatgpt_schemas import (
    ChatGPTAuthorization,
    ChatGPTCallback,
    ChatGPTCatalog,
    ChatGPTFlowView,
    ChatGPTModel,
    PersonalChatGPTView,
)
from aris.intelligence.oidc import OAuthUnavailable

VerifyLogin = Callable[[], None]
_LOG = logging.getLogger(__name__)


@dataclass
class _Flow:
    owner: UUID
    authorization: ChatGPTAuthorization
    verify: VerifyLogin = field(repr=False)
    server: ThreadingHTTPServer = field(repr=False)
    timer: Timer = field(repr=False)
    state: str = "waiting"
    error: str | None = None


class ChatGPTLocal:
    def __init__(self, oauth: ChatGPTOAuth) -> None:
        self.oauth = oauth
        self._flows: dict[UUID, _Flow] = {}
        self._catalogs: dict[UUID, tuple[UUID, str, ChatGPTCatalog]] = {}
        self._lock = RLock()
        self._closing = False

    def close(self) -> None:
        with self._lock:
            self._closing = True
            flows = tuple(self._flows.values())
        for flow in flows:
            self._end(flow, "cancelled")

    def view(self, owner: UUID, connection: UUID) -> PersonalChatGPTView:
        account = self.oauth.view(owner, connection)
        with self._lock:
            current = self._flows.get(owner)
            flow = self._view(current) if current else None
        return PersonalChatGPTView(
            connection_id=connection,
            connected=account is not None,
            email=account.email if account else None,
            flow=flow,
        )

    @staticmethod
    def _view(flow: _Flow, *, include_url: bool = False) -> ChatGPTFlowView:
        return ChatGPTFlowView.model_validate(
            {
                "flow_id": flow.authorization.attempt_id,
                "connection_id": flow.authorization.connection_id,
                "state": flow.state,
                "expires_at": flow.authorization.expires_at,
                "authorization_url": flow.authorization.authorization_url if include_url else None,
                "error_code": flow.error,
            }
        )

    def start(self, owner: UUID, connection: UUID, verify: VerifyLogin) -> ChatGPTFlowView:
        verify()
        with self._lock:
            if self._closing:
                raise DomainError("MODEL_UNAVAILABLE", "ChatGPT connection is restarting", 503)
            previous = self._flows.get(owner)
            if previous and previous.state in {"waiting", "authorizing"}:
                return self._view(previous, include_url=previous.state == "waiting")
            if sum(flow.state in {"waiting", "authorizing"} for flow in self._flows.values()) >= 16:
                raise DomainError(
                    "MODEL_BUSY", "Wait before connecting another ChatGPT account", 429
                )
            manager = self
            flow_id = uuid4()

            class Handler(BaseHTTPRequestHandler):
                def setup(self) -> None:
                    super().setup()
                    self.connection.settimeout(5)

                def log_message(self, format: str, *args: object) -> None:
                    pass  # Callback URLs contain an authorization code and must never be logged.

                def do_GET(self) -> None:
                    try:
                        ok = manager._callback(
                            owner, flow_id, self.path, self.headers.get("Host", "")
                        )
                    except Exception:
                        ok = False
                    body = (
                        "<!doctype html><meta charset=utf-8><title>A.R.I.S.</title>"
                        "<h1>ChatGPT connection</h1><p>"
                        + (
                            "Connected. Return to A.R.I.S. to choose a model."
                            if ok
                            else "Authorization was not completed. Return to A.R.I.S. to try again."
                        )
                        + "</p>"
                    ).encode()
                    self.send_response(200 if ok else 400)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header(
                        "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
                    )
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.daemon_threads = True
            server.block_on_close = False
            server.timeout = 1
            try:
                authorization = self.oauth.start(
                    owner,
                    f"http://127.0.0.1:{server.server_port}{CALLBACK_PATH}",
                    connection_id=connection,
                )
                flow_id = authorization.attempt_id
                timer = Timer(600, lambda: self._expire(owner, flow_id))
                timer.daemon = True
                flow = _Flow(owner, authorization, verify, server, timer)
                self._flows[owner] = flow
                Thread(
                    target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
                ).start()
                timer.start()
            except BaseException:
                server.server_close()
                raise
        try:
            verify()
        except Exception:
            self._end(flow, "cancelled")
            raise
        return self._view(flow, include_url=True)

    def cancel(self, owner: UUID, identifier: UUID) -> ChatGPTFlowView:
        with self._lock:
            flow = self._flows.get(owner)
            if not flow or flow.authorization.attempt_id != identifier:
                raise DomainError("NOT_FOUND", "ChatGPT connection attempt was not found", 404)
            if flow.state == "authorizing":
                raise DomainError(
                    "CONFLICT", "Authorization is finishing; wait for its result", 409
                )
            self._end(flow, "cancelled")
            return self._view(flow)

    def _expire(self, owner: UUID, identifier: UUID) -> None:
        with self._lock:
            flow = self._flows.get(owner)
            if not flow or flow.authorization.attempt_id != identifier or flow.state != "waiting":
                return
        self._end(flow, "expired")

    def _end(self, flow: _Flow, state: str, error: str | None = None) -> None:
        with self._lock:
            if flow.state not in {"waiting", "authorizing"}:
                return
            flow.state, flow.error = state, error
            flow.timer.cancel()
        flow.server.shutdown()
        flow.server.server_close()
        self.oauth.cancel_attempt(flow.owner, flow.authorization.attempt_id)

    def _callback(self, owner: UUID, identifier: UUID, path: str, host: str) -> bool:
        with self._lock:
            flow = self._flows.get(owner)
            if not flow or flow.authorization.attempt_id != identifier or flow.state != "waiting":
                return False
            expected_host = f"127.0.0.1:{flow.server.server_port}"
            if host != expected_host or len(path) > 16384:
                return False
            try:
                parsed = urlsplit(path)
                values = parse_qs(parsed.query, strict_parsing=True, max_num_fields=32)
                if (
                    parsed.path != CALLBACK_PATH
                    or parsed.scheme
                    or parsed.netloc
                    or parsed.fragment
                    or any(len(value) != 1 for value in values.values())
                    or ("iss" in values and values["iss"] != ["https://auth.openai.com"])
                ):
                    return False
                callback = ChatGPTCallback.model_validate(
                    {
                        key: value[0]
                        for key, value in values.items()
                        if key in {"state", "code", "client_id", "error"}
                    }
                )
                expected = parse_qs(urlsplit(flow.authorization.authorization_url).query)["state"][
                    0
                ]
                if not secrets.compare_digest(callback.state.encode(), expected.encode()):
                    return False
            except (ValueError, ValidationError):
                return False
            flow.state = "authorizing"
        connected = False
        try:
            flow.verify()
            self.oauth.finish(owner, identifier, callback)
            connected = True
            flow.verify()
            with self._lock:
                if self._closing or flow.state != "authorizing":
                    raise OAuthUnavailable("ChatGPT connection is closing")
        except Exception as error:
            code = (
                error.code
                if isinstance(error, OAuthUnavailable)
                else "login_changed"
                if isinstance(error, DomainError)
                else "authorization_failed"
            )
            _LOG.warning("ARIS_OAUTH authorization did not finish: %s", code)
            try:
                if connected:
                    self.oauth.sign_out(owner, flow.authorization.connection_id)
            finally:
                self._end(flow, "failed", code)
            return False
        self._end(flow, "connected")
        with self._lock:
            self._catalogs.pop(owner, None)
        return True

    def catalog(self, owner: UUID, connection: UUID) -> ChatGPTCatalog:
        before = self.oauth.view(owner, connection)
        token = self.oauth.access_token(owner, connection)
        try:
            with self.oauth.client.stream(
                "GET",
                "https://api.openai.com/v1/models",
                headers={"Authorization": "Bearer " + token.get_secret_value()},
                timeout=15,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise OAuthUnavailable(
                        "ChatGPT model choices could not be loaded",
                        code="catalog_http_" + str(response.status_code),
                    )
                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=16384):
                    content.extend(chunk)
                    if len(content) > 4 * 1024 * 1024:
                        raise OAuthUnavailable(
                            "ChatGPT model catalog exceeds its byte budget",
                            code="catalog_too_large",
                        )
                body = json.loads(content)
                if not isinstance(body, dict):
                    raise ValueError
            raw = body.get("models")
            if not isinstance(raw, list) or len(raw) > 1024:
                raise ValueError
            models = tuple(
                ChatGPTModel.model_validate(
                    {"slug": item.get("slug"), "display_name": item.get("display_name")}
                )
                for item in raw
                if isinstance(item, dict) and item.get("visibility") == "list"
            )
            if not models or len({item.slug for item in models}) != len(models):
                raise ValueError
            catalog = ChatGPTCatalog(
                connection_id=connection, models=models, loaded_at=self.oauth.clock()
            )
        except (httpx.HTTPError, ValueError):
            raise OAuthUnavailable("ChatGPT model choices could not be loaded") from None
        account = self.oauth.view(owner, connection)
        if (
            account is None
            or before is None
            or (account.client_id, account.subject) != (before.client_id, before.subject)
        ):
            raise OAuthUnavailable("Connect ChatGPT again to choose a model")
        with self._lock:
            self._catalogs[owner] = (connection, account.client_id + ":" + account.subject, catalog)
        return catalog

    def require_model(self, owner: UUID, connection: UUID, model: str) -> None:
        account = self.oauth.view(owner, connection)
        with self._lock:
            saved = self._catalogs.get(owner)
        if (
            account is None
            or saved is None
            or saved[0] != connection
            or saved[1] != account.client_id + ":" + account.subject
            or (self.oauth.clock() - saved[2].loaded_at).total_seconds() > 600
            or model not in {item.slug for item in saved[2].models}
        ):
            raise DomainError("MODEL_CATALOG_CHANGED", "Reload your ChatGPT model choices", 409)

    def sign_out(self, owner: UUID, connection: UUID) -> PersonalChatGPTView:
        with self._lock:
            flow = self._flows.get(owner)
            if flow and flow.state == "authorizing":
                raise DomainError(
                    "CONFLICT", "Wait for authorization to finish before signing out", 409
                )
        if flow:
            self._end(flow, "cancelled")
        revoked = self.oauth.sign_out(owner, connection)
        with self._lock:
            self._catalogs.pop(owner, None)
            self._flows.pop(owner, None)
        return PersonalChatGPTView(
            connection_id=connection, connected=False, remote_revocation_confirmed=revoked
        )
