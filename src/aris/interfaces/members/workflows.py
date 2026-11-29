"""Strict alternate workspace representation for explicitly selected read workflows."""

from typing import Annotated, Literal

from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from aris.core.access.schemas import AccessContract
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.plugins.host import ReadWorkflowHost, ReadWorkflowResult, RunReadWorkflow, WorkflowCatalog


class ReadWorkflowCatalog(AccessContract):
    intent: Literal["read_workflow_catalog"]


class ReadWorkflow(AccessContract):
    intent: Literal["read_workflow"]
    request: RunReadWorkflow


_INPUT: TypeAdapter[
    Annotated[ReadWorkflowCatalog | ReadWorkflow, Field(discriminator="intent")]
] = TypeAdapter(Annotated[ReadWorkflowCatalog | ReadWorkflow, Field(discriminator="intent")])


def workflow_read(
    host: ReadWorkflowHost, actor: ExternalCommandActor, payload: dict[str, JsonValue]
) -> WorkflowCatalog | ReadWorkflowResult:
    try:
        query = _INPUT.validate_python(payload)
    except ValidationError:
        raise DomainError(
            "PLUGIN_INPUT_INVALID", "Check the selected workflow and parameters", 422
        ) from None
    if isinstance(query, ReadWorkflowCatalog):
        return host.catalog()
    return host.execute(actor, query.request)
