"""Ephemeral administrator trials borrow only the original query capabilities."""

from typing import Literal

from pydantic import Field, JsonValue

from aris.core.access.schemas import AccessContract
from aris.plugins.host import ReadWorkflowResult
from aris.plugins.validation import CheckReadWorkflow


class TrialReadWorkflow(CheckReadWorkflow):
    parameters: dict[str, JsonValue] = Field(default_factory=dict, max_length=8, repr=False)


class WorkflowTrialResult(AccessContract):
    kind: Literal["declaration_trial"] = "declaration_trial"
    result: ReadWorkflowResult
