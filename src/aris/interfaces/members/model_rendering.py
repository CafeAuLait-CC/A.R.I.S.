"""Presentation-only Markdown; raw model text never becomes browser HTML or network loads."""

from html import escape

from markdown_it import MarkdownIt
from pydantic import Field

from aris.intelligence.model_workspace_schemas import ModelConversationView, ModelRunView
from aris.intelligence.role_dialogue import RoleExplanation
from aris.interfaces.members.model_proposals import ModelReservationSuggestion, captured_proposals
from aris.interfaces.members.model_reminder_proposals import (
    ModelReminderSuggestion,
    captured_reminders,
)

# Use the documented safe preset, with every automatic URL-bearing feature disabled.
# The model remains free to print a URL as text; it cannot load an image or inject a DOM ID.
_MARKDOWN = MarkdownIt(
    "js-default", {"html": False, "linkify": False, "typographer": False, "maxNesting": 20}
).disable(("image", "link", "autolink"))


class RenderedRoleExplanation(RoleExplanation):
    answer_html: str = Field(max_length=1048576, repr=False)


class RenderedModelRun(ModelRunView):
    answer_html: str = Field(max_length=1048576, repr=False)
    reservation_suggestions: tuple[ModelReservationSuggestion, ...] = Field(
        default=(), max_length=8
    )
    reminder_suggestions: tuple[ModelReminderSuggestion, ...] = Field(default=(), max_length=8)
    role_explanations: tuple[RenderedRoleExplanation, ...] = Field(
        default=(), max_length=2, exclude_if=lambda value: not value
    )


def render_answer(value: str) -> str:
    if not value:
        return ""
    if len(value) > 65536:
        raise ValueError("Model answer exceeds its presentation budget")
    try:
        markup = _MARKDOWN.render(value)
        if not isinstance(markup, str):
            raise ValueError("Markdown renderer did not return text")
        if len(markup.encode()) <= 1048576:
            return markup
    except (ValueError, RecursionError):
        pass
    return "<pre>" + escape(value) + "</pre>"


def render_model_run(value: ModelRunView) -> RenderedModelRun:
    return RenderedModelRun(
        **value.model_dump(),
        answer_html=render_answer(value.answer),
        reservation_suggestions=tuple(item[0] for item in captured_proposals(value)),
        reminder_suggestions=tuple(item[0] for item in captured_reminders(value)),
        role_explanations=tuple(
            RenderedRoleExplanation(**step.model_dump(), answer_html=render_answer(step.answer))
            for step in value.role_dialogue.responses
        )
        if value.role_dialogue is not None
        else (),
    )


class RenderedConversation(ModelConversationView):
    runs: tuple[RenderedModelRun, ...] = Field(max_length=4)


def render_conversation(value: ModelConversationView) -> RenderedConversation:
    return RenderedConversation(
        **value.model_dump(exclude={"runs"}),
        runs=tuple(render_model_run(run) for run in value.runs),
    )
