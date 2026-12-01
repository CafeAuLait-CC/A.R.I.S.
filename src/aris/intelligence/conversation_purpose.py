"""Fixed conversation purposes select server-owned role capabilities, never permissions."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from aris.intelligence.functional import TOOL_ROLES, RoleId, ToolName

ConversationPurpose = Literal["resources", "chat", "vega", "lyra", "nova"]

PURPOSE_ROLES: Mapping[ConversationPurpose, tuple[RoleId, ...]] = MappingProxyType(
    {
        "resources": ("vega", "lyra", "nova"),
        "chat": (),
        "vega": ("vega",),
        "lyra": ("lyra",),
        "nova": ("nova",),
    }
)
PURPOSE_LABELS: Mapping[ConversationPurpose, str] = MappingProxyType(
    {
        "resources": "Resource assistant",
        "chat": "General conversation · no resource tools",
        "vega": "Vega · GPU status",
        "lyra": "Lyra · My usage",
        "nova": "Nova · My reservations and reminders",
    }
)
PURPOSE_FOCUS: Mapping[ConversationPurpose, str] = MappingProxyType(
    {
        "resources": "",
        "chat": "",
        "vega": (
            "\nThis conversation is fixed to Vega hardware monitoring. Use only the provided "
            "hardware tools. For usage, reservation or reminder requests, explain that a new "
            "resource-assistant or matching-role conversation is needed; do not invent facts.\n"
        ),
        "lyra": (
            "\nThis conversation is fixed to Lyra personal usage statistics. Use only the provided "
            "personal-usage tools. Recorded use is a known subtotal when coverage is incomplete. "
            "For hardware, reservations or reminders, suggest a new matching-role conversation.\n"
        ),
        "nova": (
            "\nThis conversation is fixed to Nova personal reservations and reminders. Use only "
            "the provided Nova read and preview tools, with the existing human confirmation. "
            "For general hardware telemetry or usage statistics, suggest a new matching-role "
            "conversation rather than inventing observations.\n"
        ),
    }
)


def allows_tool(purpose: ConversationPurpose, tool: ToolName) -> bool:
    return TOOL_ROLES[tool] in PURPOSE_ROLES[purpose]


def primary_role(purpose: ConversationPurpose) -> RoleId:
    roles = PURPOSE_ROLES[purpose]
    return roles[0] if len(roles) == 1 else "aris_orchestrator"
