"""Saved read facts can suggest reminders; only the original Core flow can write."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, ValidationError

from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.intelligence.functional import FunctionalReadRuntime, ReadToolCall
from aris.intelligence.model_schemas import ModelContract
from aris.intelligence.model_workspace_schemas import ModelRunView
from aris.modules.reminders.schemas import ReminderPreview, ReplaceReminder


class ModelReminderSuggestion(ModelContract):
    evidence_id: UUID
    operation: Literal["create", "cancel", "replace"]
    expires_at: AwareDatetime


class ModelReminderHandoff(ModelContract):
    proposal: ReminderPreview


def captured_reminders(
    run: ModelRunView,
) -> tuple[tuple[ModelReminderSuggestion, ReminderPreview], ...]:
    if run.state != "completed" or run.purpose not in {"resources", "nova"}:
        return ()
    result = []
    for source in run.evidence:
        if source.facts is None or source.tool not in {
            "nova.reminders.create_preview",
            "nova.reminders.cancel_preview",
            "nova.reminders.replace_preview",
        }:
            continue
        try:
            preview = ReminderPreview.model_validate(source.facts)
        except ValidationError:
            continue
        if source.tool != "nova.reminders." + preview.operation + "_preview":
            continue
        result.append(
            (
                ModelReminderSuggestion(
                    evidence_id=source.id,
                    operation=preview.operation,
                    expires_at=min(source.read_at, preview.generated_at) + timedelta(minutes=5),
                ),
                preview,
            )
        )
    return tuple(result)


def recheck_reminder(
    run: ModelRunView,
    evidence_id: UUID,
    actor: ExternalCommandActor,
    tools: FunctionalReadRuntime,
    clock: Callable[[], datetime],
) -> ModelReminderHandoff:
    captured = next(
        (item for item in captured_reminders(run) if item[0].evidence_id == evidence_id), None
    )
    if captured is None:
        raise DomainError("NOT_FOUND", "Reminder suggestion was not found", 404)
    suggestion, original = captured

    def unexpired() -> None:
        now = clock()
        if now >= suggestion.expires_at or now < original.generated_at:
            raise DomainError(
                "MODEL_PROPOSAL_EXPIRED", "This reminder suggestion expired; ask again", 409
            )

    unexpired()
    arguments = original.parameters.model_dump(mode="json")
    if suggestion.operation == "replace":
        assert isinstance(original.parameters, ReplaceReminder)
        replacement = original.parameters.replacement
        arguments = {
            "id": str(original.parameters.previous.id),
            "replacement_id": str(replacement.id),
            "due_at": replacement.due_at.isoformat(),
            "text": replacement.text,
            "repeat": replacement.repeat.model_dump(mode="json") if replacement.repeat else None,
            "clear_repeat": replacement.repeat is None,
        }
    if suggestion.operation == "cancel":
        arguments.pop("expected_version")
        arguments.pop("expected_series_version", None)
    try:
        result = tools.open_session("nova", actor, max_calls=1).invoke(
            ReadToolCall(
                name="nova.reminders." + suggestion.operation + "_preview", arguments=arguments
            )
        )
    except DomainError as error:
        if error.status in {404, 409, 422}:
            raise DomainError(
                "MODEL_PROPOSAL_CHANGED",
                "The reminder changed or its time is no longer valid; ask again",
                409,
            ) from None
        raise
    current = ReminderPreview.model_validate(result.facts)
    unexpired()
    if (
        current.operation != original.operation
        or current.command != original.command
        or current.parameters != original.parameters
        or current.reminder != original.reminder
    ):
        raise DomainError("MODEL_PROPOSAL_CHANGED", "The reminder changed; ask again", 409)
    return ModelReminderHandoff(proposal=current)
