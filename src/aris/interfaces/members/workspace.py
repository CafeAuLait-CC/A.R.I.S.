"""Alternate JSON representation of the authenticated portal overview."""

from collections.abc import Callable

from pydantic import BaseModel, JsonValue

WORKSPACE_MEDIA_TYPE = "application/vnd.aris.workspace+json"
WorkspaceReader = Callable[[str, str, dict[str, JsonValue]], BaseModel]
