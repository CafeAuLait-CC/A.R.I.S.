"""Bounded inputs and safe views for the authenticated model workspace."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator

from aris.intelligence.chatgpt_schemas import PersonalChatGPTView
from aris.intelligence.dialogue_lifecycle import DialogueEnding, DialogueLimits
from aris.intelligence.model_evidence import (
    ConversationPurpose,
    ModelParentReference,
    ModelReadEvidence,
)
from aris.intelligence.model_pricing import ModelPricing
from aris.intelligence.model_schemas import ModelConnection, ModelContract, Protocol
from aris.intelligence.model_usage import ModelBudget, ModelUsageGroup, ModelUsageTotals
from aris.intelligence.role_dialogue import (
    RoleDialogueProgress,
    RoleDialogueSettings,
    RoleInvocationUsage,
)


class SaveModelConnection(ModelContract):
    connection_id: UUID
    expected_version: int = Field(ge=0, strict=True)
    label: str = Field(min_length=1, max_length=96)
    configuration: ModelConnection
    credential: SecretStr | None = Field(default=None, min_length=1, max_length=8192, repr=False)
    shared: bool = Field(default=False, strict=True)
    enabled: bool = Field(default=True, strict=True)
    pricing: ModelPricing | None = Field(default=None, exclude_if=lambda value: value is None)
    clear_pricing: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def pricing_choice(self) -> "SaveModelConnection":
        if self.pricing is not None and self.clear_pricing:
            raise ValueError("Choose new token rates or remove them")
        return self

    @field_validator("label")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a connection name")
        return value.strip()


class ModelConnectionView(ModelContract):
    id: UUID
    label: str
    protocol: Protocol
    model: str
    version: int
    enabled: bool
    shared: bool
    owned: bool
    editable: bool
    configuration: ModelConnection | None = None
    pricing: ModelPricing | None = Field(default=None, exclude_if=lambda value: value is None)


class ModelWorkspaceView(ModelContract):
    connections: tuple[ModelConnectionView, ...]
    can_manage_shared: bool
    budget: ModelBudget = Field(default_factory=ModelBudget)
    chatgpt: PersonalChatGPTView | None = None
    active_run: "ModelRunView | None" = None
    recent_runs: tuple["ModelRunSummary", ...] = Field(default=(), max_length=20)
    conversations: tuple["ModelConversationSummary", ...] = Field(default=(), max_length=20)
    conversations_more: bool = False


class AskModel(ModelContract):
    connection_id: UUID
    client_request_id: UUID
    prompt: str = Field(min_length=1, max_length=8192, repr=False)
    conversation_id: UUID | None = None
    expected_version: int | None = Field(default=None, ge=1, strict=True)
    purpose: ConversationPurpose | None = None
    parent_conversation_id: UUID | None = None
    parent_turn: int | None = Field(default=None, ge=1, le=2000, strict=True)
    recover_run_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    confirm_model_change: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    expected_connection_version: int | None = Field(
        default=None, ge=1, strict=True, exclude_if=lambda value: value is None
    )
    dialogue_limits: DialogueLimits | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    role_dialogue: RoleDialogueSettings | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def conversation_version(self) -> "AskModel":
        if self.role_dialogue is not None and (
            self.purpose not in (None, "resources")
            or self.conversation_id is not None
            or self.parent_conversation_id is not None
            or self.recover_run_id is not None
            or self.confirm_model_change
            or (self.dialogue_limits is not None and self.dialogue_limits.max_turns != 1)
        ):
            raise ValueError("A finite role explanation requires a new single-question session")
        if (self.conversation_id is None) != (self.expected_version is None):
            raise ValueError("Continuing a conversation requires its current version")
        if (self.parent_conversation_id is None) != (self.parent_turn is None):
            raise ValueError("A branch requires both source conversation and completed turn")
        if self.parent_conversation_id is not None and self.conversation_id is not None:
            raise ValueError("A branch starts a new conversation")
        if self.recover_run_id is not None and (
            not self.confirm_model_change
            or self.parent_conversation_id is not None
            or self.conversation_id is not None
        ):
            raise ValueError("Recovering a failed question requires a confirmed new model branch")
        if (
            self.confirm_model_change
            and self.parent_conversation_id is None
            and self.recover_run_id is None
        ):
            raise ValueError("A confirmed model change starts a branch from a completed answer")
        if self.confirm_model_change != (self.expected_connection_version is not None):
            raise ValueError("A model-change confirmation requires the selected connection version")
        if self.conversation_id is not None and self.dialogue_limits is not None:
            raise ValueError("Dialogue limits are fixed when the conversation starts")
        return self

    @field_validator("prompt")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a question")
        return value.strip()


class ModelRunView(ModelContract):
    source_access: Literal["restricted"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    id: UUID
    connection_id: UUID
    state: Literal["pending", "running", "completed", "failed", "interrupted", "cancelled"]
    prompt: str = Field(repr=False)
    answer: str = Field(repr=False)
    error_code: str | None
    created_at: datetime
    finished_at: datetime | None
    business_commands_executed: Literal[False] = False
    conversation_id: UUID | None = None
    turn_index: int | None = None
    context_turns: int = Field(default=0, ge=0, le=16)
    context_omitted: int = Field(default=0, ge=0)
    evidence: tuple[ModelReadEvidence, ...] = Field(default=(), max_length=8, repr=False)
    purpose: ConversationPurpose = "resources"
    parent: ModelParentReference | None = None
    role_dialogue: RoleDialogueProgress | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    role_usage: tuple[RoleInvocationUsage, ...] = Field(
        default=(), max_length=2, exclude_if=lambda value: not value
    )


class ModelRunSummary(ModelContract):
    id: UUID
    prompt_excerpt: str = Field(max_length=160)
    state: str
    created_at: datetime


class RenameModelConversation(ModelContract):
    conversation_id: UUID
    expected_version: int = Field(ge=1, le=2000, strict=True)
    expected_title: str = Field(min_length=1, max_length=96, repr=False)
    title: str = Field(min_length=1, max_length=96, repr=False)

    @field_validator("title")
    @classmethod
    def title_text(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(character) < 32 for character in value):
            raise ValueError("Enter a single-line conversation title")
        return value


class ModelConversationSummary(ModelContract):
    id: UUID
    connection_id: UUID
    title: str = Field(max_length=96)
    version: int = Field(ge=1, le=2000)
    updated_at: datetime
    limits: DialogueLimits | None = Field(default=None, exclude_if=lambda value: value is None)
    ending: DialogueEnding | None = Field(default=None, exclude_if=lambda value: value is None)


class ModelConversationPage(ModelContract):
    items: tuple[ModelConversationSummary, ...] = Field(max_length=20)
    before: datetime | None = None
    before_id: UUID | None = None


class ModelConversationView(ModelContract):
    source_access: Literal["restricted"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    conversation: ModelConversationSummary
    runs: tuple[ModelRunView, ...] = Field(max_length=4)
    before_turn: int | None = Field(default=None, ge=1)
    can_continue: bool
    can_restart: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    purpose: ConversationPurpose = "resources"
    parent: ModelParentReference | None = None


class ModelConversationUsage(ModelContract):
    conversation_id: UUID
    accepted_questions: int = Field(ge=0, le=2000)
    totals: ModelUsageTotals
    in_progress: int = Field(ge=0)
    read_at: datetime


class ModelUsageView(ModelContract):
    by_model: tuple[ModelUsageGroup, ...] = Field(default=(), max_length=128)
    groups_truncated: bool = False
    start_at: datetime
    end_at: datetime
    scope: Literal["own", "workspace"]
    totals: ModelUsageTotals
    in_progress: int = Field(ge=0)
    budget: ModelBudget = Field(default_factory=ModelBudget)


class SavePersonalChatGPT(ModelContract):
    expected_version: int = Field(ge=0, strict=True)
    model: str = Field(min_length=1, max_length=256, pattern=r"^[^\s\x00-\x1f]+$")
    label: str = Field(default="My ChatGPT", min_length=1, max_length=96)
