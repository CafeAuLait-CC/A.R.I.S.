"""Local public-client OAuth. Call from a worker thread, never from an event loop."""

import base64
import hashlib
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4, uuid5

import httpx
from pydantic import JsonValue, SecretStr, ValidationError

from aris.intelligence.chatgpt_schemas import (
    ChatGPTAccount,
    ChatGPTAttempt,
    ChatGPTAuthorization,
    ChatGPTCallback,
    ChatGPTConnectionView,
    ChatGPTRegistration,
)
from aris.intelligence.credential_vault import PrivateModelVault
from aris.intelligence.oidc import OAuthUnavailable, OpenAIOIDC, bounded_json

AUTHORIZE = "https://auth.openai.com/api/accounts/authorize"
TOKEN = "https://auth.openai.com/api/accounts/oauth/token"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
CALLBACK_PATH = "/ai/oauth/callback"


class GrantRejected(OAuthUnavailable):
    """A definitive grant rejection requires fresh user authorization."""


def _private_payload(value: ChatGPTAccount | ChatGPTAttempt) -> dict[str, JsonValue]:
    body = value.model_dump(mode="json")
    for name in type(value).model_fields:
        field = getattr(value, name)
        if isinstance(field, SecretStr):
            body[name] = field.get_secret_value()
    return cast(dict[str, JsonValue], body)


class ChatGPTOAuth:
    def __init__(
        self,
        vault: PrivateModelVault,
        client: httpx.Client,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        oidc: OpenAIOIDC | None = None,
    ) -> None:
        self.vault, self.client, self.clock = vault, client, clock
        self.oidc = oidc or OpenAIOIDC(client)

    def _load(
        self, owner: UUID, connection: UUID
    ) -> tuple[ChatGPTRegistration | None, ChatGPTAccount | None, int]:
        body = self.vault.read(owner, connection)
        if body is None:
            return None, None, 0
        try:
            registration = ChatGPTRegistration.model_validate(body["registration"])
            account = (
                ChatGPTAccount.model_validate(body["account"]) if body.get("account") else None
            )
            generation = body["generation"]
            if type(generation) is not int or generation < 1:
                raise ValueError
            if registration.host_id != self.vault.host_id:
                raise ValueError
            if account is not None and any(
                getattr(account, name) != getattr(registration, name)
                for name in type(registration).model_fields
            ):
                raise ValueError
            return registration, account, generation
        except (ValueError, KeyError):
            raise OAuthUnavailable("Stored ChatGPT registration is invalid") from None

    def start(
        self, owner_id: UUID, redirect_uri: str, *, connection_id: UUID | None = None
    ) -> ChatGPTAuthorization:
        try:
            parsed = urlsplit(redirect_uri)
            port = parsed.port
        except ValueError:
            raise ValueError("Invalid ChatGPT callback") from None
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.path != CALLBACK_PATH
            or port is None
            or not 1 <= port <= 65535
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("ChatGPT authorization requires the local loopback callback")
        connection_id = connection_id or uuid4()
        with self.vault.locked(connection_id):
            registration, _, generation = self._load(owner_id, connection_id)
            hint = self.vault.read(owner_id, self._hint_id(connection_id))
            client_id = (
                registration.client_id
                if registration
                else (
                    hint.get("client_id")
                    if hint and hint.get("host_id") == self.vault.host_id
                    else None
                )
            )
            if client_id is not None and (
                not isinstance(client_id, str)
                or not client_id
                or len(client_id) > 256
                or client_id == "dynamic_agent_client"
            ):
                raise OAuthUnavailable("Stored ChatGPT registration hint is invalid")
        now = self.clock()
        attempt_id = uuid4()
        verifier, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        state = str(attempt_id) + "." + secrets.token_urlsafe(32)
        attempt = ChatGPTAttempt(
            owner_id=owner_id,
            connection_id=connection_id,
            state=SecretStr(state),
            nonce=SecretStr(nonce),
            verifier=SecretStr(verifier),
            redirect_uri=redirect_uri,
            created_at=now,
            expires_at=now + timedelta(minutes=10),
            expected_client_id=client_id,
            expected_subject=registration.subject if registration else None,
            expected_generation=generation,
        )
        with self.vault.locked(attempt_id):
            self.vault.write(owner_id, attempt_id, _private_payload(attempt))
        parameters = {
            "client_id": client_id or "dynamic_agent_client",
            "ext_agent_host_id": self.vault.host_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": SCOPES,
            "resource": RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode(),
        }
        if client_id is None:
            parameters["agent_name_hint"] = "A.R.I.S."
        elif registration is not None and registration.email:
            parameters["login_hint"] = registration.email
        return ChatGPTAuthorization(
            attempt_id=attempt_id,
            connection_id=connection_id,
            authorization_url=AUTHORIZE + "?" + urlencode(parameters),
            expires_at=attempt.expires_at,
        )

    def finish(
        self, owner_id: UUID, attempt_id: UUID, callback: ChatGPTCallback
    ) -> ChatGPTConnectionView:
        with self.vault.locked(attempt_id):
            value = self.vault.read(owner_id, attempt_id)
            try:
                attempt = ChatGPTAttempt.model_validate(value)
            except ValidationError:
                raise OAuthUnavailable("ChatGPT authorization attempt is unavailable") from None
            if (
                attempt.owner_id != owner_id
                or attempt.exchanged
                or self.clock() >= attempt.expires_at
                or not secrets.compare_digest(
                    callback.state.encode(), attempt.state.get_secret_value().encode()
                )
            ):
                raise OAuthUnavailable("ChatGPT authorization attempt is invalid or expired")
            if callback.error:
                self.vault.delete(owner_id, attempt_id)
                raise OAuthUnavailable("ChatGPT authorization was not completed")
            client_id = callback.client_id or attempt.expected_client_id
            if (
                not callback.code
                or not client_id
                or client_id == "dynamic_agent_client"
                or (
                    attempt.expected_client_id is not None
                    and client_id != attempt.expected_client_id
                )
            ):
                raise OAuthUnavailable("ChatGPT authorization registration does not match")
            # Consume before exchange: a lost response must start a fresh flow, not replay a code.
            self.vault.write(
                owner_id,
                attempt_id,
                _private_payload(attempt.model_copy(update={"exchanged": True})),
            )
        with self.vault.locked(attempt.connection_id):
            _, _, generation = self._load(owner_id, attempt.connection_id)
            if generation != attempt.expected_generation:
                raise OAuthUnavailable("ChatGPT connection changed; start authorization again")
            # Retain only an unverified client hint when exchange fails; never treat it as identity.
            self.vault.write(
                owner_id,
                self._hint_id(attempt.connection_id),
                {"client_id": client_id, "host_id": self.vault.host_id},
            )
            token = self._token(
                {
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": callback.code.get_secret_value(),
                    "code_verifier": attempt.verifier.get_secret_value(),
                    "redirect_uri": attempt.redirect_uri,
                    "resource": RESOURCE,
                }
            )
            try:
                account = self._account(token, client_id, nonce=attempt.nonce)
                if (
                    attempt.expected_subject is not None
                    and account.subject != attempt.expected_subject
                ):
                    raise OAuthUnavailable("ChatGPT account does not match the selected connection")
            except (OAuthUnavailable, ValueError) as error:
                self._revoke_unstored(client_id, token)
                raise OAuthUnavailable(
                    "ChatGPT account or plan permission could not be verified",
                    code=error.code
                    if isinstance(error, OAuthUnavailable)
                    else "token_response_invalid",
                ) from None
            self._save(owner_id, attempt.connection_id, account, generation + 1)
        with self.vault.locked(attempt_id):
            self.vault.delete(owner_id, attempt_id)
        return self._view(attempt.connection_id, account)

    def _token(self, data: dict[str, str]) -> dict[str, Any]:
        try:
            response = self.client.post(TOKEN, data=data, timeout=15, follow_redirects=False)
            if response.status_code in {400, 401} and len(response.content) <= 131072:
                try:
                    error = response.json()
                except ValueError:
                    error = None
                if isinstance(error, dict) and error.get("error") in {
                    "invalid_grant",
                    "invalid_client",
                }:
                    raise GrantRejected(
                        "ChatGPT authorization expired; connect again", code=error["error"]
                    )
            if response.status_code != 200:
                raise OAuthUnavailable(
                    "ChatGPT token exchange was rejected",
                    code="token_http_" + str(response.status_code),
                )
            return bounded_json(response)
        except httpx.HTTPError:
            raise OAuthUnavailable(
                "ChatGPT token exchange could not be completed", code="token_network"
            ) from None

    def _account(
        self,
        response: dict[str, Any],
        client_id: str,
        *,
        nonce: SecretStr | None,
        previous: ChatGPTAccount | None = None,
    ) -> ChatGPTAccount:
        try:
            scope, expires = response["scope"], response["expires_in"]
            if (
                response.get("token_type", "").lower() != "bearer"
                or not isinstance(scope, str)
                or type(expires) is not int
                or not 1 <= expires <= 86400
            ):
                raise ValueError
            if "chatgpt.tokens.use.direct" not in scope.split():
                raise OAuthUnavailable(
                    "ChatGPT plan usage was not enabled", code="plan_permission_missing"
                )
            raw_id = response.get("id_token")
            if raw_id is None and previous is not None:
                # No new identity claim is made when a refresh omits its optional ID token.
                id_token, subject, email = previous.id_token, previous.subject, previous.email
            else:
                if not isinstance(raw_id, str) or not raw_id:
                    raise ValueError
                id_token = SecretStr(raw_id)
                claims = self.oidc.validate(id_token, client_id, nonce=nonce)
                subject, email = claims["sub"], claims.get("email")
                if previous is not None and subject != previous.subject:
                    raise ValueError
            now = self.clock()
            return ChatGPTAccount(
                client_id=client_id,
                host_id=self.vault.host_id,
                subject=subject,
                email=email,
                access_token=response["access_token"],
                refresh_token=response["refresh_token"],
                id_token=id_token,
                scopes=tuple(scope.split()),
                saved_at=now,
                expires_at=now + timedelta(seconds=expires),
                earliest_refresh_at=response.get("earliest_refresh_at"),
            )
        except (ValueError, KeyError, AttributeError):
            raise OAuthUnavailable(
                "ChatGPT tokens or granted scopes are invalid", code="token_response_invalid"
            ) from None

    def _save(
        self, owner: UUID, connection: UUID, account: ChatGPTAccount, generation: int
    ) -> None:
        registration = ChatGPTRegistration(
            **{name: getattr(account, name) for name in ChatGPTRegistration.model_fields}
        )
        self.vault.write(
            owner,
            connection,
            {
                "registration": registration.model_dump(mode="json"),
                "account": _private_payload(account),
                "generation": generation,
            },
        )

    def access_token(self, owner_id: UUID, connection_id: UUID) -> SecretStr:
        with self.vault.locked(connection_id):
            _, account, generation = self._load(owner_id, connection_id)
            if account is None:
                raise OAuthUnavailable("Connect your ChatGPT account to continue")
            now = self.clock()
            if now < account.expires_at - timedelta(seconds=60):
                return account.access_token
            if account.earliest_refresh_at is not None and now < account.earliest_refresh_at:
                if now < account.expires_at:
                    return account.access_token
                raise OAuthUnavailable("ChatGPT token renewal is not available yet")
            try:
                token = self._token(
                    {
                        "grant_type": "refresh_token",
                        "client_id": account.client_id,
                        "refresh_token": account.refresh_token.get_secret_value(),
                        "resource": RESOURCE,
                    }
                )
            except GrantRejected:
                self._clear(owner_id, connection_id, account, generation)
                raise
            try:
                renewed = self._account(token, account.client_id, nonce=None, previous=account)
            except OAuthUnavailable:
                # Rotation may have consumed the previous refresh token; do not retry it.
                self._revoke_unstored(account.client_id, token)
                self._clear(owner_id, connection_id, account, generation)
                raise
            self._save(owner_id, connection_id, renewed, generation + 1)
            return renewed.access_token

    @staticmethod
    def _hint_id(connection: UUID) -> UUID:
        return uuid5(connection, "aris-chatgpt-issued-client")

    def _clear(
        self, owner: UUID, connection: UUID, account: ChatGPTRegistration, generation: int
    ) -> None:
        registration = ChatGPTRegistration(
            **{name: getattr(account, name) for name in ChatGPTRegistration.model_fields}
        )
        self.vault.write(
            owner,
            connection,
            {
                "registration": registration.model_dump(mode="json"),
                "account": None,
                "generation": generation + 1,
            },
        )

    def view(self, owner_id: UUID, connection_id: UUID) -> ChatGPTConnectionView | None:
        with self.vault.locked(connection_id):
            _, account, _ = self._load(owner_id, connection_id)
            return self._view(connection_id, account) if account else None

    def cancel_attempt(self, owner_id: UUID, attempt_id: UUID) -> None:
        with self.vault.locked(attempt_id):
            self.vault.delete(owner_id, attempt_id)

    def _revoke_unstored(self, client_id: str, token: dict[str, Any]) -> bool:
        refresh = token.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            return False
        try:
            response = self.client.post(
                self.oidc.revocation_endpoint(),
                data={"client_id": client_id, "token": refresh, "token_type_hint": "refresh_token"},
                timeout=10,
                follow_redirects=False,
            )
            return response.status_code == 200
        except (OAuthUnavailable, httpx.HTTPError, ValueError, RuntimeError):
            return False

    def sign_out(self, owner_id: UUID, connection_id: UUID) -> bool:
        with self.vault.locked(connection_id):
            registration, account, generation = self._load(owner_id, connection_id)
            revoked = account is None or self._revoke_unstored(
                account.client_id, {"refresh_token": account.refresh_token.get_secret_value()}
            )
            if registration is not None:
                self.vault.write(
                    owner_id,
                    connection_id,
                    {
                        "registration": registration.model_dump(mode="json"),
                        "account": None,
                        "generation": generation + 1,
                    },
                )
            return revoked

    @staticmethod
    def _view(connection: UUID, account: ChatGPTAccount) -> ChatGPTConnectionView:
        return ChatGPTConnectionView(
            connection_id=connection,
            subject=account.subject,
            client_id=account.client_id,
            email=account.email,
            expires_at=account.expires_at,
        )
