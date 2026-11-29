"""Authenticated model workspace under the existing browser transport and CSRF boundary."""

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, TypeAdapter, ValidationError

from aris.core.access.sessions import LoginSessionService
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.model_service import ModelWorkspaceService
from aris.intelligence.model_workspace_schemas import AskModel, SaveModelConnection

MODEL_MEDIA_TYPE = "application/vnd.aris.models+json"


class ReadConnections(ModelContract):
    action: Literal["connections"]


class SaveConnection(ModelContract):
    action: Literal["save_connection"]
    request: SaveModelConnection


class ReadModelUsage(ModelContract):
    action: Literal["usage"]
    scope: Literal["own", "workspace"] = "own"
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None


class Ask(ModelContract):
    action: Literal["ask"]
    request: AskModel


class ReadRun(ModelContract):
    action: Literal["run", "cancel"]
    run_id: UUID


type ModelInput = Annotated[
    ReadConnections | SaveConnection | ReadModelUsage | Ask | ReadRun,
    Field(discriminator="action"),
]
MODEL_INPUT: TypeAdapter[ModelInput] = TypeAdapter(ModelInput)


class ModelPortal:
    def __init__(
        self, login: LoginSessionService, service: ModelWorkspaceService, executor: ModelExecutor
    ) -> None:
        if (
            login.sessions is not service.sessions
            or login.namespace != service.namespace
            or executor.service is not service
        ):
            raise ValueError("Model workspace must share this portal identity and database")
        self.login, self.service, self.executor = login, service, executor

    async def operate(
        self, token: str, request_id: str, payload: dict[str, JsonValue]
    ) -> ModelContract:
        try:
            query = MODEL_INPUT.validate_python(payload)
        except ValidationError:
            raise DomainError("VALIDATION_ERROR", "Invalid model workspace request", 422) from None
        current = await asyncio.to_thread(self.login.current, token)
        actor = ExternalCommandActor(subject=current.subject, request_id=request_id)
        launch = None
        result: ModelContract
        if isinstance(query, ReadConnections):
            result = await asyncio.to_thread(self.service.workspace, actor)
        elif isinstance(query, SaveConnection):
            result = await asyncio.to_thread(self.service.save_connection, actor, query.request)
        elif isinstance(query, ReadModelUsage):
            result = await asyncio.to_thread(
                self.service.usage,
                actor,
                query.start_at or datetime(1970, 1, 1, tzinfo=UTC),
                query.end_at or self.service.clock(),
                workspace=query.scope == "workspace",
            )
        elif isinstance(query, Ask):
            run, created = await asyncio.to_thread(self.service.submit, actor, query.request)
            result = run
            if created:
                launch = run.id
        else:
            if query.action == "cancel":
                await self.executor.cancel(actor, query.run_id)
            result = await asyncio.to_thread(self.service.read_run, actor, query.run_id)
        try:
            after = await asyncio.to_thread(self.login.current, token)
        except DomainError:
            if launch is not None:
                await asyncio.to_thread(
                    self.service.finish_run,
                    actor,
                    launch,
                    expected_owner=current.principal.user_id,
                    error_code="login_changed",
                )
            raise
        if after.subject != current.subject or after.principal.user_id != current.principal.user_id:
            if launch is not None:
                await asyncio.to_thread(self.service.cancel, actor, launch)
            raise DomainError("PERMISSION_DENIED", "Member login changed", 403)
        if launch is not None:
            try:
                self.executor.launch(actor, current.principal.user_id, launch)
            except DomainError:
                await asyncio.to_thread(self.service.cancel, actor, launch)
                raise
        return result
