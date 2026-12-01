"""Captured read results are evidence of an earlier read, never present authorization."""

import json
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from aris.intelligence.conversation_purpose import ConversationPurpose as ConversationPurpose
from aris.intelligence.conversation_purpose import allows_tool
from aris.intelligence.functional import ROLE_NAMES, TOOL_ROLES, RoleId, ToolName
from aris.intelligence.model_schemas import ModelContract

MAX_DETAIL_BYTES = 196608


class ModelReadEvidence(ModelContract):
    id: UUID
    tool: ToolName
    role_id: RoleId
    read_at: AwareDatetime
    facts: dict[str, JsonValue] | None = Field(default=None, repr=False)
    error_code: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def bounded_fact(self) -> "ModelReadEvidence":
        if TOOL_ROLES[self.tool] != self.role_id or self.role_id not in ROLE_NAMES:
            raise ValueError("Read evidence role differs from its tool")
        if (self.facts is None) == (self.error_code is None):
            raise ValueError("Read evidence requires either facts or an unavailable outcome")
        if (
            self.facts is not None
            and len(json.dumps(self.facts, allow_nan=False, ensure_ascii=False).encode()) > 65536
        ):
            raise ValueError("Captured facts exceed their read budget")
        return self


class ModelParentReference(ModelContract):
    conversation_id: UUID
    through_turn: int = Field(ge=1, le=2000, strict=True)
    depth: int = Field(ge=1, le=8, strict=True)
    history_turns: int = Field(ge=1, le=16000, strict=True)
    model_change_confirmed: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )


class ModelRunDetails(ModelContract):
    purpose: ConversationPurpose = "resources"
    parent: ModelParentReference | None = None
    evidence: tuple[ModelReadEvidence, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def bounded_details(self) -> "ModelRunDetails":
        if self.purpose == "chat" and self.evidence:
            raise ValueError("General conversations cannot contain resource tool evidence")
        if any(not allows_tool(self.purpose, item.tool) for item in self.evidence):
            raise ValueError("Captured evidence differs from this conversation's fixed role")
        if len({item.id for item in self.evidence}) != len(self.evidence):
            raise ValueError("Captured read identifiers must be unique")
        if len(self.model_dump_json().encode()) > MAX_DETAIL_BYTES:
            raise ValueError("Model result details exceed their byte budget")
        return self
