"""Private ChatGPT OAuth records, distinct from the application's login session."""

from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, SecretStr, model_validator

from aris.intelligence.model_schemas import ModelContract


class ChatGPTRegistration(ModelContract):
    issuer: Literal["https://auth.openai.com"] = "https://auth.openai.com"
    subject: str = Field(min_length=1, max_length=256)
    client_id: str = Field(min_length=1, max_length=256)
    host_id: str = Field(pattern=r"^urn:uuid:[a-f0-9-]{36}$")
    email: str | None = Field(default=None, max_length=320)


class ChatGPTAccount(ChatGPTRegistration):
    access_token: SecretStr = Field(repr=False)
    refresh_token: SecretStr = Field(repr=False)
    id_token: SecretStr = Field(repr=False)
    scopes: tuple[str, ...] = Field(max_length=64)
    saved_at: AwareDatetime
    expires_at: AwareDatetime
    earliest_refresh_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def valid_registration(self) -> "ChatGPTAccount":
        if (
            self.client_id == "dynamic_agent_client"
            or self.expires_at <= self.saved_at
            or self.expires_at - self.saved_at > timedelta(days=1)
            or "chatgpt.tokens.use.direct" not in self.scopes
            or not all(
                token.get_secret_value()
                for token in (self.access_token, self.refresh_token, self.id_token)
            )
        ):
            raise ValueError("ChatGPT registration lacks credentials or plan permission")
        return self


class ChatGPTAttempt(ModelContract):
    owner_id: UUID
    connection_id: UUID
    state: SecretStr = Field(repr=False)
    nonce: SecretStr = Field(repr=False)
    verifier: SecretStr = Field(repr=False)
    redirect_uri: str
    created_at: AwareDatetime
    expires_at: AwareDatetime
    expected_client_id: str | None = None
    expected_subject: str | None = None
    expected_generation: int = Field(default=0, ge=0, strict=True)
    exchanged: bool = False


class ChatGPTAuthorization(ModelContract):
    attempt_id: UUID
    connection_id: UUID
    authorization_url: str = Field(repr=False)
    expires_at: AwareDatetime


class ChatGPTCallback(ModelContract):
    state: str = Field(min_length=32, max_length=256, repr=False)
    code: SecretStr | None = Field(default=None, repr=False)
    client_id: str | None = Field(default=None, min_length=1, max_length=256)
    error: str | None = Field(default=None, max_length=128)


class ChatGPTConnectionView(ModelContract):
    connection_id: UUID
    subject: str
    client_id: str
    email: str | None
    expires_at: AwareDatetime


class ChatGPTModel(ModelContract):
    slug: str = Field(min_length=1, max_length=256, pattern=r"^[^\s\x00-\x1f]+$")
    display_name: str = Field(min_length=1, max_length=256)


class ChatGPTCatalog(ModelContract):
    connection_id: UUID
    models: tuple[ChatGPTModel, ...] = Field(max_length=256)
    loaded_at: AwareDatetime


class ChatGPTFlowView(ModelContract):
    flow_id: UUID
    connection_id: UUID
    state: Literal["waiting", "authorizing", "connected", "failed", "cancelled", "expired"]
    expires_at: AwareDatetime
    authorization_url: str | None = Field(default=None, repr=False)
    error_code: str | None = None


class PersonalChatGPTView(ModelContract):
    connection_id: UUID
    connected: bool
    email: str | None = None
    flow: ChatGPTFlowView | None = None
    local_browser_required: Literal[True] = True
    remote_revocation_confirmed: bool | None = None
